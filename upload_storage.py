"""Private, validated dataset upload storage shared by the Flask entry points."""

import csv
import gzip
import hashlib
from io import BytesIO, StringIO
import json
import math
import mimetypes
import os
import shutil
import sqlite3
import tarfile
import time
import uuid
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from datetime import datetime, timedelta, timezone

from werkzeug.utils import secure_filename

import database


ALLOWED_EXTENSIONS = {
    "csv", "tsv", "txt", "xlsx", "xls", "xml", "json", "jsonl", "ndjson",
    "parquet", "db", "sqlite", "sqlite3", "sql", "npy", "npz", "arff",
    "feather", "avro", "orc", "h5", "hdf5", "sav", "dta", "rds", "rdata",
    "mat", "geojson", "shp",
    "zip", "tar", "gz", "bz2", "7z", "arrow", "yaml", "yml", "log", "dat",
    "bin", "pt", "pth", "tfrecord", "tfrecords", "parquet.gzip", "csv.gz",
    "xlsb", "ods", "numbers", "md", "html", "netcdf", "nc", "grib", "fits",
    "las", "laz", "gpx", "kml", "parquet.snappy", "sas7bdat",
    "pdf", "docx", "pptx", "jpg", "jpeg", "png", "gif",
}
ALLOWED_MIME_TYPES = {
    "csv": {"text/csv", "text/plain", "application/vnd.ms-excel", "application/octet-stream"},
    "tsv": {"text/tab-separated-values", "text/plain", "application/octet-stream"},
    "txt": {"text/plain", "application/octet-stream"},
    "xlsx": {"application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "application/zip", "application/octet-stream"},
    "xls": {"application/vnd.ms-excel", "application/octet-stream"},
    "xml": {"application/xml", "text/xml", "text/plain", "application/octet-stream"},
    "json": {"application/json", "text/json", "text/plain", "application/octet-stream"},
    "jsonl": {"application/json", "text/plain", "application/octet-stream"},
    "ndjson": {"application/x-ndjson", "application/json", "text/plain", "application/octet-stream"},
    "parquet": {"application/vnd.apache.parquet", "application/octet-stream"},
    "db": {"application/x-sqlite3", "application/vnd.sqlite3", "application/octet-stream"},
    "sqlite": {"application/x-sqlite3", "application/vnd.sqlite3", "application/octet-stream"},
    "sqlite3": {"application/x-sqlite3", "application/vnd.sqlite3", "application/octet-stream"},
    "sql": {"application/sql", "text/x-sql", "text/plain", "application/octet-stream"},
    "npy": {"application/x-npy", "application/octet-stream"},
    "npz": {"application/x-npz", "application/zip", "application/octet-stream"},
    "arff": {"text/plain", "application/octet-stream"},
    "zip": {"application/zip", "application/x-zip-compressed", "application/octet-stream"},
    "tar": {"application/x-tar", "application/octet-stream"},
    "gz": {"application/gzip", "application/x-gzip", "application/octet-stream"},
    "7z": {"application/x-7z-compressed", "application/octet-stream"},
    "pdf": {"application/pdf", "application/octet-stream"},
    "docx": {"application/vnd.openxmlformats-officedocument.wordprocessingml.document", "application/zip", "application/octet-stream"},
    "pptx": {"application/vnd.openxmlformats-officedocument.presentationml.presentation", "application/zip", "application/octet-stream"},
    "jpg": {"image/jpeg", "application/octet-stream"},
    "jpeg": {"image/jpeg", "application/octet-stream"},
    "png": {"image/png", "application/octet-stream"},
    "gif": {"image/gif", "application/octet-stream"},
}
for _extension in {
    "feather", "avro", "orc", "h5", "hdf5", "sav", "dta", "rds", "rdata",
    "mat", "geojson", "shp", "bz2", "arrow", "yaml", "yml", "log", "dat",
    "bin", "pt", "pth", "tfrecord", "tfrecords", "parquet.gzip", "csv.gz",
    "xlsb", "ods", "numbers", "md", "html", "netcdf", "nc", "grib", "fits",
    "las", "laz", "gpx", "kml", "parquet.snappy", "sas7bdat",
}:
    _detected_mime = mimetypes.guess_type(f"dataset.{_extension}")[0]
    ALLOWED_MIME_TYPES[_extension] = {
        "application/octet-stream",
        *([_detected_mime] if _detected_mime else []),
    }
ALLOWED_MIME_TYPES["arrow"].update({"application/vnd.apache.arrow.file", "application/vnd.apache.arrow.stream"})
ALLOWED_MIME_TYPES["yaml"].update({"application/yaml", "text/yaml"})
ALLOWED_MIME_TYPES["yml"].update({"application/yaml", "text/yaml"})
ALLOWED_MIME_TYPES["md"].add("text/markdown")
ALLOWED_MIME_TYPES["html"].add("text/html")
ALLOWED_MIME_TYPES["numbers"].add("application/vnd.apple.numbers")
ALLOWED_MIME_TYPES["netcdf"].update({"application/x-netcdf", "application/netcdf"})
ALLOWED_MIME_TYPES["nc"].update({"application/x-netcdf", "application/netcdf"})
ALLOWED_MIME_TYPES["gpx"].add("application/gpx+xml")
ALLOWED_MIME_TYPES["kml"].add("application/vnd.google-earth.kml+xml")

CHUNK_DATA_EXTENSIONS = {
    "csv", "xlsx", "xls", "json", "xml", "txt", "tsv", "parquet", "feather",
    "avro", "orc", "h5", "hdf5", "db", "sqlite", "sqlite3", "sql", "sav", "dta",
    "rds", "rdata", "mat", "geojson", "shp", "zip", "npy", "npz", "arff",
    "gz", "bz2", "7z", "arrow", "jsonl", "ndjson", "yaml", "yml", "log", "dat",
    "bin", "pt", "pth", "tfrecord", "tfrecords", "parquet.gzip", "csv.gz",
    "xlsb", "ods", "numbers", "md", "html", "netcdf", "nc", "grib", "fits",
    "las", "laz", "gpx", "kml", "parquet.snappy", "sas7bdat",
}
MAX_UPLOAD_BYTES = 4096 * 1024 * 1024
MAX_IN_MEMORY_PARSE_BYTES = 64 * 1024 * 1024
MAX_DATASET_PREVIEW_ROWS = 10000
MAX_DATASET_PREVIEW_CELLS = 1_000_000
MAX_XLS_PROCESSING_BYTES = 64 * 1024 * 1024
MAX_XLSX_EXPANDED_BYTES = 256 * 1024 * 1024
MAX_CONCURRENT_UPLOADS_PER_USER = 2


def get_max_upload_bytes() -> int:
    return MAX_UPLOAD_BYTES


def get_chunk_expiration_hours() -> int:
    return max(1, int(os.getenv("GW_UPLOAD_CHUNK_EXPIRATION_HOURS", "72")))


def _read_text(path: Path) -> str:
    raw = path.read_bytes()
    if b"\x00" in raw:
        raise ValueError("The uploaded file is not valid text.")
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("cp1252")


_TABULAR_EXTENSIONS = {
    "csv", "tsv", "txt", "xlsx", "xls", "xml", "json", "jsonl", "ndjson",
    "parquet", "db", "sqlite", "sqlite3", "sql", "npy", "npz", "arff",
    "feather", "avro", "orc", "h5", "hdf5", "sav", "dta", "rds", "rdata",
    "mat", "geojson", "shp", "zip", "arrow", "csv.gz", "parquet.gzip",
    "parquet.snappy", "xlsb", "ods", "sas7bdat",
}


def _extension(filename: str) -> str:
    name = Path(str(filename)).name.lower()
    for extension in ("parquet.gzip", "parquet.snappy", "csv.gz"):
        if name.endswith(f".{extension}"):
            return extension
    return Path(name).suffix.lower().lstrip(".")


def _sql_connection(raw: bytes) -> sqlite3.Connection:
    """Load a restricted SQLite dump in memory; never permit arbitrary SQL operations."""
    try:
        script = raw.decode("utf-8-sig")
    except UnicodeDecodeError as error:
        raise ValueError("SQL dump must be UTF-8 encoded.") from error
    connection = sqlite3.connect(":memory:")
    allowed_actions = {
        sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_INSERT,
        sqlite3.SQLITE_CREATE_TABLE, sqlite3.SQLITE_TRANSACTION,
    }
    for action_name in ("SQLITE_SAVEPOINT", "SQLITE_CREATE_INDEX"):
        action = getattr(sqlite3, action_name, None)
        if action is not None:
            allowed_actions.add(action)

    def authorize(action, _arg1, _arg2, _database, _trigger):
        if action == getattr(sqlite3, "SQLITE_PRAGMA", None):
            return sqlite3.SQLITE_OK if (
                str(_arg1).lower() == "foreign_keys" and str(_arg2).lower() in {"0", "1", "off", "on"}
            ) else sqlite3.SQLITE_DENY
        if action == sqlite3.SQLITE_UPDATE and str(_arg1).lower() in {"sqlite_master", "sqlite_schema"}:
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_OK if action in allowed_actions else sqlite3.SQLITE_DENY

    deadline = time.monotonic() + 5
    connection.set_authorizer(authorize)
    connection.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
    try:
        connection.executescript(script)
    except sqlite3.DatabaseError as error:
        connection.close()
        raise ValueError(
            "SQL dump contains unsupported operations or exceeded the processing time limit. "
            "Only CREATE TABLE, INSERT, read operations, and the foreign_keys pragma are allowed."
        ) from error
    connection.set_progress_handler(None, 0)
    connection.set_authorizer(None)
    return connection


def _sqlite_connection(extension: str, raw: bytes) -> sqlite3.Connection:
    if extension == "sql":
        return _sql_connection(raw)
    connection = sqlite3.connect(":memory:")
    try:
        connection.deserialize(raw)
        connection.execute("PRAGMA query_only = ON")
        return connection
    except (sqlite3.DatabaseError, AttributeError) as error:
        connection.close()
        raise ValueError("Could not read the SQLite database file.") from error


def _sqlite_tables(connection: sqlite3.Connection) -> List[str]:
    tables = connection.execute(
        "SELECT name, sql FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ).fetchall()
    return [name for name, create_sql in tables if not str(create_sql or "").upper().startswith("CREATE VIRTUAL TABLE")]


def dataset_options(filename: str, raw: bytes) -> List[str]:
    """Return selectable table/array names for multi-table or multi-array files."""
    extension = _extension(filename)
    if extension in {"db", "sqlite", "sqlite3", "sql"}:
        connection = _sqlite_connection(extension, raw)
        try:
            return _sqlite_tables(connection)
        finally:
            connection.close()
    if extension == "npz":
        import numpy as np
        try:
            with np.load(BytesIO(raw), allow_pickle=False) as archive:
                return list(archive.files)
        except (ValueError, OSError) as error:
            raise ValueError(f"Could not read the NumPy archive: {error}") from error
    return []


def _array_frame(array, name: str):
    import numpy as np
    import pandas as pd
    values = np.asarray(array)
    if values.dtype.hasobject:
        raise ValueError("Object arrays are not supported; save the data using a non-object NumPy dtype.")
    if values.dtype.names:
        return pd.DataFrame.from_records(values)
    if values.ndim == 0:
        return pd.DataFrame({name: [values.item()]})
    if values.ndim == 1:
        return pd.DataFrame({name: values})
    if values.ndim == 2:
        return pd.DataFrame(values)
    flattened = values.reshape(values.shape[0], -1)
    return pd.DataFrame(flattened)


def read_dataset(filename: str, raw: bytes, selection: Optional[str] = None):
    """Read supported, non-executable tabular formats into a pandas DataFrame."""
    import numpy as np
    import pandas as pd

    extension = _extension(filename)
    if extension not in _TABULAR_EXTENSIONS:
        if extension in {"pkl", "pickle"}:
            raise ValueError("Pickle files are not accepted because loading them can execute arbitrary code. Export as CSV or Parquet.")
        raise ValueError(f"Unsupported data format: .{extension or '(no extension)'}")
    if extension in {"csv.gz", "parquet.gzip"}:
        try:
            with gzip.GzipFile(fileobj=BytesIO(raw)) as compressed:
                raw = compressed.read(MAX_IN_MEMORY_PARSE_BYTES + 1)
        except OSError as error:
            raise ValueError("The uploaded GZIP dataset is invalid.") from error
        if len(raw) > MAX_IN_MEMORY_PARSE_BYTES:
            raise ValueError("The decompressed dataset is too large for safe in-process preview.")
        extension = "csv" if extension == "csv.gz" else "parquet"
    elif extension == "parquet.snappy":
        extension = "parquet"
    elif extension == "arrow":
        extension = "feather"
    bio = BytesIO(raw)
    if extension in {"csv", "tsv", "txt"}:
        if extension == "csv":
            try:
                return pd.read_csv(bio)
            except UnicodeDecodeError:
                bio.seek(0)
                return pd.read_csv(bio, encoding="latin-1")
        if extension == "tsv":
            return pd.read_csv(bio, sep="\t")
        sample = raw[:4096].decode("utf-8-sig", errors="replace")
        try:
            delimiter = csv.Sniffer().sniff(sample, delimiters=",\t;|").delimiter
        except csv.Error:
            delimiter = ","
        return pd.read_csv(bio, sep=delimiter)
    if extension in {"xlsx", "xls", "xlsb", "ods"}:
        try:
            engine = {"xlsb": "pyxlsb", "ods": "odf"}.get(extension)
            return pd.read_excel(bio, engine=engine)
        except ImportError as error:
            package = {
                "xls": "xlrd", "xlsx": "openpyxl", "xlsb": "pyxlsb", "ods": "odfpy",
            }[extension]
            raise ValueError(f"Install `{package}` to read .{extension} files.") from error
    if extension == "json":
        value = json.loads(raw.decode("utf-8-sig"))
        if isinstance(value, dict):
            for key in ("data", "records", "results", "rows"):
                if isinstance(value.get(key), list):
                    value = value[key]
                    break
        if isinstance(value, list):
            return pd.json_normalize(value)
        if isinstance(value, dict):
            return pd.json_normalize(value)
        raise ValueError("JSON must contain an object or an array of records.")
    if extension in {"jsonl", "ndjson"}:
        return pd.read_json(bio, lines=True)
    if extension == "xml":
        frame = pd.read_xml(bio, parser="etree")
        if frame is None:
            raise ValueError("XML file did not contain a readable table.")
        return frame
    if extension == "parquet":
        try:
            return pd.read_parquet(bio)
        except ImportError as error:
            raise ValueError("Install `pyarrow` (or `fastparquet`) to read Parquet files.") from error
    if extension == "sas7bdat":
        return pd.read_sas(bio, format="sas7bdat")
    if extension in {"db", "sqlite", "sqlite3", "sql"}:
        connection = _sqlite_connection(extension, raw)
        try:
            tables = _sqlite_tables(connection)
            if not tables:
                raise ValueError("No readable tables were found in this database.")
            if selection not in tables:
                if len(tables) != 1:
                    raise ValueError("Select a table to load: " + ", ".join(tables))
                selection = tables[0]
            quoted_table = '"' + selection.replace('"', '""') + '"'
            try:
                return pd.read_sql_query(f"SELECT * FROM {quoted_table}", connection)
            except sqlite3.DatabaseError as error:
                raise ValueError(f"Could not read table `{selection}`: {error}") from error
        finally:
            connection.close()
    if extension in {"npy", "npz"}:
        try:
            if extension == "npy":
                array = np.load(bio, allow_pickle=False)
                return _array_frame(array, Path(filename).stem)
            with np.load(bio, allow_pickle=False) as archive:
                options = list(archive.files)
                if not options:
                    raise ValueError("NumPy archive contains no arrays.")
                if selection not in options:
                    if len(options) != 1:
                        raise ValueError("Select an array to load: " + ", ".join(options))
                    selection = options[0]
                return _array_frame(archive[selection], selection)
        except (ValueError, OSError) as error:
            if "Select an array" in str(error) or "contains no arrays" in str(error):
                raise
            raise ValueError(f"Could not read the NumPy file: {error}") from error
    if extension == "arff":
        try:
            from scipy.io import arff
            records, _metadata = arff.loadarff(StringIO(raw.decode("utf-8-sig")))
            frame = pd.DataFrame(records)
            for column in frame.select_dtypes(include=["object"]).columns:
                frame[column] = frame[column].map(
                    lambda value: value.decode("utf-8") if isinstance(value, bytes) else value
                )
            return frame
        except ImportError as error:
            raise ValueError("Install `scipy` to read ARFF files.") from error
    if extension in {"feather", "orc"}:
        try:
            reader = pd.read_feather if extension == "feather" else pd.read_orc
            return reader(bio)
        except ImportError as error:
            raise ValueError(f"Install `pyarrow` to read .{extension} files.") from error
    if extension in {"sav", "dta"}:
        try:
            reader = pd.read_spss if extension == "sav" else pd.read_stata
            return reader(bio)
        except ImportError as error:
            raise ValueError(f"Install `pyreadstat` to read .{extension} files.") from error
    if extension in {"rds", "rdata"}:
        try:
            import pyreadr
        except ImportError as error:
            raise ValueError(f"Install `pyreadr` to read .{extension} files.") from error
        objects = pyreadr.read_r(bio)
        if not objects:
            raise ValueError("The R data file contains no readable objects.")
        if selection not in objects:
            if len(objects) != 1:
                raise ValueError("Select an object to load: " + ", ".join(objects))
            selection = next(iter(objects))
        return objects[selection]
    if extension == "mat":
        try:
            from scipy.io import loadmat
        except ImportError as error:
            raise ValueError("Install `scipy` to read MAT files.") from error
        objects = {
            name: value for name, value in loadmat(bio).items()
            if not name.startswith("__") and isinstance(value, np.ndarray)
        }
        if not objects:
            raise ValueError("The MAT file contains no readable arrays.")
        if selection not in objects:
            if len(objects) != 1:
                raise ValueError("Select an array to load: " + ", ".join(objects))
            selection = next(iter(objects))
        return _array_frame(objects[selection], selection)
    if extension in {"h5", "hdf5"}:
        try:
            import h5py
        except ImportError as error:
            raise ValueError("Install `h5py` to read HDF5 files.") from error
        try:
            with h5py.File(bio, "r") as archive:
                datasets = {}
                archive.visititems(
                    lambda name, value: datasets.__setitem__(name, value[()])
                    if isinstance(value, h5py.Dataset) else None
                )
        except OSError as error:
            raise ValueError("Could not read the HDF5 file.") from error
        if not datasets:
            raise ValueError("The HDF5 file contains no readable datasets.")
        if selection not in datasets:
            if len(datasets) != 1:
                raise ValueError("Select a dataset to load: " + ", ".join(datasets))
            selection = next(iter(datasets))
        return _array_frame(np.asarray(datasets[selection]), selection)
    if extension == "geojson":
        value = json.loads(raw.decode("utf-8-sig"))
        features = value.get("features") if isinstance(value, dict) else None
        if not isinstance(features, list):
            raise ValueError("GeoJSON must contain a FeatureCollection.")
        rows = []
        for feature in features:
            properties = feature.get("properties") or {}
            geometry = feature.get("geometry")
            rows.append({
                **properties,
                "geometry_type": geometry.get("type") if isinstance(geometry, dict) else None,
                "coordinates": json.dumps(geometry.get("coordinates")) if isinstance(geometry, dict) else None,
            })
        return pd.DataFrame(rows)
    if extension == "shp":
        try:
            import geopandas as gpd
        except ImportError as error:
            raise ValueError("Install `geopandas` to read SHP files.") from error
        try:
            return gpd.read_file(bio)
        except Exception as error:
            raise ValueError(
                "Could not read the SHP file. Upload it with its companion files or as a ZIP archive."
            ) from error
    if extension == "avro":
        try:
            from fastavro import reader as avro_reader
        except ImportError as error:
            raise ValueError("Install `fastavro` to read Avro files.") from error
        try:
            return pd.DataFrame(list(avro_reader(bio)))
        except Exception as error:
            raise ValueError(f"Could not read the Avro dataset: {error}") from error
    if extension == "zip":
        raise ValueError("ZIP files are stored as archives and cannot be previewed as tabular data.")
    raise ValueError(f"Unsupported data format: .{extension}")


def _inspect_file(path: Path, extension: str) -> Tuple[
    str, Optional[int], Optional[int], Optional[List[str]], Optional[Dict[str, Any]]
]:
    """Validate file signatures and inspect spreadsheet headers without loading a workbook."""
    with path.open("rb") as stream:
        header = stream.read(16)
    if extension == "xlsx":
        if not zipfile.is_zipfile(path):
            raise ValueError("The uploaded file does not match its file extension.")
        with zipfile.ZipFile(path) as archive:
            entries = archive.infolist()
            names = {entry.filename for entry in entries}
            if "[Content_Types].xml" not in names or "xl/workbook.xml" not in names:
                raise ValueError("The uploaded file is not a valid XLSX workbook.")
            if sum(entry.file_size for entry in entries) > MAX_XLSX_EXPANDED_BYTES or any(
                entry.compress_size and entry.file_size / entry.compress_size > 200
                for entry in entries
            ):
                raise ValueError(
                    "This XLSX workbook expands to an unsafe or excessively complex size. "
                    "Save it as CSV or split the workbook into smaller files."
                )
        if path.stat().st_size > MAX_XLS_PROCESSING_BYTES:
            return "STORED", None, None, None, None
        try:
            from openpyxl import load_workbook
            workbook = load_workbook(path, read_only=True, data_only=True)
            try:
                sheet = workbook.active
                header_row = next(sheet.iter_rows(min_row=1, max_row=1, values_only=True), ())
                columns = [
                    str(value) if value is not None else f"Column {index + 1}"
                    for index, value in enumerate(header_row)
                ]
                row_count = max(0, (sheet.max_row or 1) - 1)
            finally:
                workbook.close()
            return "READY", row_count, len(columns), columns, None
        except Exception as error:
            raise ValueError(
                "Could not safely read the XLSX workbook. Verify that it is valid and not excessively complex."
            ) from error
    if extension in {"docx", "pptx", "zip"} and not zipfile.is_zipfile(path):
        raise ValueError("The uploaded file does not match its file extension.")
    if extension == "xls" and not header.startswith(bytes.fromhex("D0CF11E0A1B11AE1")):
        raise ValueError("The uploaded file does not match its file extension.")
    if extension == "pdf" and not header.startswith(b"%PDF-"):
        raise ValueError("The uploaded file does not match its file extension.")
    if extension == "png" and not header.startswith(bytes.fromhex("89504E470D0A1A0A")):
        raise ValueError("The uploaded file does not match its file extension.")
    if extension in {"jpg", "jpeg"} and not header.startswith(bytes.fromhex("FFD8FF")):
        raise ValueError("The uploaded file does not match its file extension.")
    if extension == "gif" and not header.startswith((b"GIF87a", b"GIF89a")):
        raise ValueError("The uploaded file does not match its file extension.")
    if extension == "gz" and not header.startswith(bytes.fromhex("1F8B")):
        raise ValueError("The uploaded file does not match its file extension.")
    if extension == "7z" and not header.startswith(bytes.fromhex("377ABCAF271C")):
        raise ValueError("The uploaded file does not match its file extension.")
    if extension == "tar" and not tarfile.is_tarfile(path):
        raise ValueError("The uploaded file does not match its file extension.")

    if extension in {"csv", "tsv", "txt"}:
        import pandas as pd

        delimiter = "\t" if extension == "tsv" else ","
        with path.open("rb") as stream:
            if b"\x00" in stream.read(65536):
                raise ValueError("The uploaded CSV contains binary data.")

        def summarize_csv(encoding: str):
            with pd.read_csv(
                path, sep=delimiter, chunksize=1000, encoding=encoding
            ) as chunks:
                first_chunk = next(chunks)
                if first_chunk.empty or not len(first_chunk.columns):
                    raise ValueError("The uploaded CSV must contain a header and at least one data row.")
                columns = [str(column) for column in first_chunk.columns]
                if len(columns) > 2000:
                    raise ValueError("This CSV has too many columns to process safely (maximum 2000).")
                aggregates = {}

                def add_numeric_values(frame):
                    for column in frame.columns:
                        values = pd.to_numeric(frame[column], errors="coerce").dropna()
                        values = values[values.map(math.isfinite)]
                        count = int(values.count())
                        if not count:
                            continue
                        total = float(values.sum())
                        minimum = float(values.min())
                        maximum = float(values.max())
                        aggregate = aggregates.setdefault(
                            str(column), {"count": 0, "sum": 0.0, "min": minimum, "max": maximum}
                        )
                        aggregate["count"] += count
                        new_total = aggregate["sum"] + total if aggregate["sum"] is not None else None
                        aggregate["sum"] = new_total if new_total is not None and math.isfinite(new_total) else None
                        aggregate["min"] = min(aggregate["min"], minimum)
                        aggregate["max"] = max(aggregate["max"], maximum)

                row_count = len(first_chunk)
                add_numeric_values(first_chunk)
                last_heartbeat = time.monotonic()
                for frame in chunks:
                    row_count += len(frame)
                    add_numeric_values(frame)
                    if time.monotonic() - last_heartbeat >= 60:
                        _touch_chunk_assembly(path)
                        last_heartbeat = time.monotonic()
                for aggregate in aggregates.values():
                    aggregate["mean"] = (
                        aggregate["sum"] / aggregate["count"]
                        if aggregate["sum"] is not None else None
                    )
                return row_count, columns, {
                    "row_count": row_count,
                    "numeric_columns": aggregates,
                }

        try:
            row_count, columns, summary = summarize_csv("utf-8-sig")
        except StopIteration as error:
            raise ValueError("The uploaded CSV must contain a header and at least one data row.") from error
        except UnicodeDecodeError:
            try:
                row_count, columns, summary = summarize_csv("cp1252")
            except (StopIteration, pd.errors.ParserError) as error:
                raise ValueError(f"Could not read the CSV dataset: {error}") from error
        except pd.errors.ParserError as error:
            raise ValueError(f"Could not read the CSV dataset: {error}") from error
        return "READY", row_count, len(columns), columns, summary
    if extension == "json":
        value = json.loads(_read_text(path))
        rows = value if isinstance(value, list) else value.get("data", [value]) if isinstance(value, dict) else [value]
        columns = sorted({str(key) for row in rows if isinstance(row, dict) for key in row})
        return "READY", len(rows), len(columns), columns, None
    if extension in {"jsonl", "ndjson"}:
        rows = [json.loads(line) for line in _read_text(path).splitlines() if line.strip()]
        columns = sorted({str(key) for row in rows if isinstance(row, dict) for key in row})
        return "READY", len(rows), len(columns), columns, None
    if extension == "xml":
        root = ET.parse(path).getroot()
        names = sorted({child.tag for child in root})
        return "READY", len(root), len(names), names, None
    if extension == "xls":
        if path.stat().st_size > MAX_XLS_PROCESSING_BYTES:
            return "STORED", None, None, None, None
        try:
            import xlrd
            workbook = xlrd.open_workbook(str(path), on_demand=True)
            try:
                sheet = workbook.sheet_by_index(0)
                columns = [
                    str(sheet.cell_value(0, index)) if sheet.ncols else f"Column {index + 1}"
                    for index in range(sheet.ncols)
                ]
                row_count = max(0, sheet.nrows - 1)
            finally:
                workbook.release_resources()
            return "READY", row_count, len(columns), columns, None
        except Exception as error:
            raise ValueError("Could not safely read this XLS workbook.") from error
    if extension in {"parquet", "db", "sqlite", "sqlite3", "sql", "npy", "npz", "arff"}:
        raw = path.read_bytes()
        options = dataset_options(path.name, raw)
        frame = read_dataset(path.name, raw, options[0] if options else None)
        columns = [str(column) for column in frame.columns]
        return "READY", int(len(frame.index)), len(columns), columns, None
    if extension == "zip" and not zipfile.is_zipfile(path):
        raise ValueError("The uploaded file is not a valid ZIP archive.")
    return "STORED", None, None, None, None


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def preview_dataset(upload_id: int, user_id: int, max_rows: int = MAX_DATASET_PREVIEW_ROWS) -> Dict[str, Any]:
    """Read a bounded dataset preview without materializing the uploaded file in memory."""
    import pandas as pd

    conn = database.get_db_connection()
    try:
        row = conn.execute(
            "SELECT * FROM uploads WHERE id = ? AND user_id = ?",
            (upload_id, user_id),
        ).fetchone()
        upload = dict(row) if row else None
    finally:
        conn.close()
    if not upload:
        raise ValueError("Upload not found or access denied.")

    root = database.UPLOAD_DIR.resolve()
    path = (root / upload["saved_name"]).resolve()
    if (path.parent not in {root, (root / str(user_id)).resolve()}) or not path.is_file():
        raise ValueError("The stored dataset is unavailable.")
    extension = _extension(upload["original_name"])
    if extension not in CHUNK_DATA_EXTENSIONS:
        raise ValueError("Preview is not supported for this file type.")

    column_count = max(1, int(upload["column_count"] or 1))
    rows_to_read = max(
        1,
        min(
            int(max_rows),
            MAX_DATASET_PREVIEW_ROWS,
            MAX_DATASET_PREVIEW_CELLS // column_count,
        ),
    )
    try:
        if extension == "csv":
            try:
                with pd.read_csv(path, chunksize=rows_to_read, encoding="utf-8-sig") as chunk_reader:
                    frame = next(chunk_reader)
            except UnicodeDecodeError:
                with pd.read_csv(path, chunksize=rows_to_read, encoding="cp1252") as chunk_reader:
                    frame = next(chunk_reader)
        elif extension == "xlsx":
            if path.stat().st_size > MAX_XLS_PROCESSING_BYTES:
                raise ValueError(
                    "This XLSX file is stored, but is too large for safe in-process preview. "
                    "Convert it to CSV or split it into smaller workbooks."
                )
            from openpyxl import load_workbook
            workbook = load_workbook(path, read_only=True, data_only=True)
            try:
                sheet = workbook.active
                values = list(sheet.iter_rows(
                    min_row=1, max_row=rows_to_read + 1, values_only=True
                ))
            finally:
                workbook.close()
            if not values:
                raise ValueError("The workbook contains no readable rows.")
            columns = [
                str(value) if value is not None else f"Column {index + 1}"
                for index, value in enumerate(values[0])
            ]
            frame = pd.DataFrame(values[1:], columns=columns)
        elif extension == "xls":
            if path.stat().st_size > MAX_XLS_PROCESSING_BYTES:
                raise ValueError(
                    "This XLS file is stored, but is too large for safe in-process preview. "
                    "Convert it to XLSX or CSV to analyze it."
                )
            import xlrd
            workbook = xlrd.open_workbook(str(path), on_demand=True)
            try:
                sheet = workbook.sheet_by_index(0)
                columns = [
                    str(value) if value not in (None, "") else f"Column {index + 1}"
                    for index, value in enumerate(sheet.row_values(0))
                ]
                values = [
                    sheet.row_values(index)
                    for index in range(1, min(sheet.nrows, rows_to_read + 1))
                ]
            finally:
                workbook.release_resources()
            frame = pd.DataFrame(values, columns=columns)
        else:
            if path.stat().st_size > MAX_IN_MEMORY_PARSE_BYTES:
                raise ValueError(
                    f"This {extension.upper()} file is stored, but is too large for safe in-process preview."
                )
            raw = path.read_bytes()
            options = dataset_options(path.name, raw)
            frame = read_dataset(path.name, raw, options[0] if options else None)
            frame = frame.head(rows_to_read)
    except StopIteration as error:
        raise ValueError("The dataset contains a header but no data rows.") from error
    except OSError as error:
        raise ValueError("Could not read the stored dataset because of a storage error.") from error
    except (ValueError, zipfile.BadZipFile) as error:
        raise ValueError(f"Could not create a safe dataset preview: {error}") from error

    columns = [str(column) for column in frame.columns]
    rows = json.loads(frame.to_json(orient="records", date_format="iso", default_handler=str))
    return {
        "success": True,
        "columns": columns,
        "rows": rows,
        "preview_rows": len(rows),
        "row_count": upload["row_count"],
        "file_size": upload["file_size"],
        "summary": (
            json.loads(upload["summary_json"])
            if upload.get("summary_json") else None
        ),
        "is_preview": True,
        "notice": (
            "The complete dataset is stored securely. This dashboard preview is limited "
            f"to the first {len(rows):,} rows to protect browser and server memory."
        ),
    }


def _chunks_root() -> Path:
    root = database.UPLOAD_DIR / ".chunks"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _user_storage_dir(user_id: int) -> Path:
    root = database.UPLOAD_DIR.resolve()
    user_dir = (root / str(int(user_id))).resolve()
    if user_dir.parent != root:
        raise ValueError("Invalid user storage identifier.")
    user_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    return user_dir


def _touch_chunk_assembly(path: Path) -> None:
    parts = path.name.split(".")
    upload_id = parts[1] if len(parts) == 3 and not parts[0] else ""
    if not upload_id:
        return
    conn = database.get_db_connection()
    try:
        conn.execute(
            "UPDATE chunk_uploads SET updated_at = CURRENT_TIMESTAMP WHERE upload_id = ? AND status = 'ASSEMBLING'",
            (upload_id,),
        )
        conn.commit()
    finally:
        conn.close()


def _recover_stale_chunk_assembly(upload_id: str, user_id: int) -> bool:
    conn = database.get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT status, updated_at, extension FROM chunk_uploads WHERE upload_id = ? AND user_id = ?",
            (upload_id, user_id),
        ).fetchone()
        if not row or row["status"] != "ASSEMBLING":
            conn.rollback()
            return False
        stale = conn.execute(
            "SELECT ? < datetime('now', '-15 minutes')",
            (row["updated_at"],),
        ).fetchone()[0]
        if not stale:
            conn.rollback()
            return False
        conn.execute(
            """
            UPDATE chunk_uploads
            SET status = 'IN_PROGRESS',
                last_error = 'File assembly was interrupted. Retry to assemble the stored chunks.',
                updated_at = CURRENT_TIMESTAMP
            WHERE upload_id = ? AND user_id = ? AND status = 'ASSEMBLING'
            """,
            (upload_id, user_id),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    partial_path = _user_storage_dir(user_id) / f".{upload_id}.{row['extension']}"
    partial_path.unlink(missing_ok=True)
    return True


def cleanup_expired_chunk_uploads() -> int:
    root = _chunks_root()
    removed = 0
    conn = database.get_db_connection()
    try:
        rows = conn.execute(
            "SELECT upload_id FROM chunk_uploads WHERE expires_at < ? OR status IN ('FAILED', 'CANCELLED')",
            (datetime.now(timezone.utc).replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S"),),
        ).fetchall()
        for row in rows:
            upload_id = row["upload_id"]
            session_dir = (root / upload_id).resolve()
            if session_dir.parent == root.resolve():
                shutil.rmtree(session_dir, ignore_errors=True)
            conn.execute("DELETE FROM chunk_uploads WHERE upload_id = ?", (upload_id,))
            removed += 1
        conn.commit()
    finally:
        conn.close()
    return removed


def init_chunk_upload(user_id: int, original_name: str, total_size: int, chunk_size: int) -> Dict[str, Any]:
    cleanup_expired_chunk_uploads()
    basename = str(original_name).replace("\\", "/").rsplit("/", 1)[-1]
    safe_name = secure_filename(basename)
    extension = _extension(safe_name)
    if not safe_name or extension not in CHUNK_DATA_EXTENSIONS:
        raise ValueError("This dataset file type is not supported.")
    max_size = get_max_upload_bytes()
    if total_size <= 0:
        raise ValueError("The uploaded file is empty.")
    if total_size > max_size:
        raise ValueError(f"File too large (maximum {max_size // (1024 * 1024)} MB).")
    if chunk_size < 64 * 1024 or chunk_size > 32 * 1024 * 1024:
        raise ValueError("Chunk size must be between 64 KB and 32 MB.")
    upload_id = uuid.uuid4().hex
    chunk_count = (total_size + chunk_size - 1) // chunk_size
    expires_at = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=get_chunk_expiration_hours())
    root = _chunks_root()
    session_dir = root / upload_id
    conn = database.get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        active_uploads = conn.execute(
            """
            SELECT COUNT(*) FROM chunk_uploads
            WHERE user_id = ? AND status IN ('IN_PROGRESS', 'ASSEMBLING')
            """,
            (user_id,),
        ).fetchone()[0]
        if active_uploads >= MAX_CONCURRENT_UPLOADS_PER_USER:
            raise ValueError("Finish or cancel an existing upload before starting another.")
        free_bytes = shutil.disk_usage(database.UPLOAD_DIR).free
        reserved_bytes = conn.execute(
            """
            SELECT COALESCE(SUM(total_size * 2 - received_size), 0)
            FROM chunk_uploads
            WHERE status IN ('IN_PROGRESS', 'ASSEMBLING')
            """
        ).fetchone()[0]
        if free_bytes < reserved_bytes + (total_size * 2):
            raise ValueError(
                "Insufficient disk space. This upload needs temporary room for its chunks "
                "and assembled file."
            )
        session_dir.mkdir(mode=0o700)
        conn.execute(
            """
            INSERT INTO chunk_uploads (
                upload_id, user_id, original_name, extension, total_size,
                received_size, chunk_size, chunk_count, expires_at, status
            ) VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?, 'IN_PROGRESS')
            """,
            (
                upload_id, user_id, safe_name, extension, total_size,
                chunk_size, chunk_count, expires_at.strftime("%Y-%m-%d %H:%M:%S"),
            ),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        if session_dir.exists():
            shutil.rmtree(session_dir, ignore_errors=True)
        raise
    finally:
        conn.close()
    return {
        "upload_id": upload_id,
        "chunk_size": chunk_size,
        "chunk_count": chunk_count,
        "total_size": total_size,
        "expires_at": expires_at.isoformat(),
        "max_upload_bytes": max_size,
    }


def get_chunk_upload(upload_id: str, user_id: int) -> Optional[Dict[str, Any]]:
    conn = database.get_db_connection()
    try:
        row = conn.execute(
            "SELECT * FROM chunk_uploads WHERE upload_id = ? AND user_id = ?",
            (upload_id, user_id),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def _chunk_session_dir(upload_id: str) -> Path:
    root = _chunks_root().resolve()
    session_dir = (root / upload_id).resolve()
    if session_dir.parent != root:
        raise ValueError("Invalid upload identifier.")
    return session_dir


def store_chunk(upload_id: str, user_id: int, chunk_index: int, chunk_stream: Any, chunk_hash: Optional[str] = None) -> Dict[str, Any]:
    session = get_chunk_upload(upload_id, user_id)
    if not session:
        raise ValueError("Upload session not found or access denied.")
    if session["status"] != "IN_PROGRESS":
        raise ValueError("Upload session is no longer active.")
    if chunk_index < 0 or chunk_index >= session["chunk_count"]:
        raise ValueError("Chunk index is outside the declared file.")
    if not chunk_hash or len(chunk_hash) != 64 or any(
        character not in "0123456789abcdefABCDEF" for character in chunk_hash
    ):
        raise ValueError("A valid SHA-256 checksum is required for every chunk.")

    session_dir = _chunk_session_dir(upload_id)
    session_dir.mkdir(mode=0o700, exist_ok=True)
    chunk_path = session_dir / f"chunk-{chunk_index:010d}.part"

    max_chunk_request = 32 * 1024 * 1024
    temporary_path = session_dir / f".chunk-{chunk_index:010d}.{uuid.uuid4().hex}.tmp"
    digest = hashlib.sha256()
    written = 0
    try:
        with temporary_path.open("xb") as destination:
            while True:
                block = chunk_stream.read(1024 * 1024)
                if not block:
                    break
                written += len(block)
                if written > max_chunk_request:
                    raise ValueError("Chunk exceeds the permitted chunk size.")
                digest.update(block)
                destination.write(block)
        checksum = digest.hexdigest()
        if chunk_hash.lower() != checksum:
            raise ValueError("Chunk integrity verification failed.")
        expected_index_size = session["chunk_size"] if chunk_index < session["chunk_count"] - 1 else (
            session["total_size"] - session["chunk_size"] * (session["chunk_count"] - 1)
        )
        if written != expected_index_size:
            raise ValueError(f"Unexpected chunk size: received {written}, expected {expected_index_size}.")
        free_bytes = shutil.disk_usage(database.UPLOAD_DIR).free
        if free_bytes < written:
            raise ValueError("Insufficient disk space for chunk storage.")
        if chunk_path.exists():
            existing_size = chunk_path.stat().st_size
            existing_digest = _sha256(chunk_path)
            if existing_size != written or existing_digest != checksum:
                raise ValueError(
                    "This chunk index already contains different data. Cancel this upload and start again."
                )
            duplicate = True
            temporary_path.unlink()
        else:
            try:
                os.link(temporary_path, chunk_path)
                duplicate = False
                temporary_path.unlink()
            except FileExistsError:
                existing_size = chunk_path.stat().st_size
                existing_digest = _sha256(chunk_path)
                if existing_size != written or existing_digest != checksum:
                    raise ValueError(
                        "This chunk index already contains different data. Cancel this upload and start again."
                    )
                duplicate = True
                temporary_path.unlink()
    except Exception:
        temporary_path.unlink(missing_ok=True)
        raise

    received_size = sum(part.stat().st_size for part in session_dir.glob("chunk-*.part"))
    conn = database.get_db_connection()
    try:
        conn.execute(
            """
            INSERT OR REPLACE INTO chunk_upload_parts
                (upload_id, chunk_index, chunk_size, checksum)
            VALUES (?, ?, ?, ?)
            """,
            (upload_id, chunk_index, written, checksum),
        )
        conn.execute(
            "UPDATE chunk_uploads SET received_size = ?, updated_at = CURRENT_TIMESTAMP WHERE upload_id = ?",
            (received_size, upload_id),
        )
        conn.commit()
    finally:
        conn.close()
    return {
        "upload_id": upload_id, "chunk_index": chunk_index, "received": True, "duplicate": duplicate,
        "chunk_size": written, "received_size": received_size, "total_size": session["total_size"],
        "checksum": checksum,
    }


def get_chunk_status(upload_id: str, user_id: int) -> Dict[str, Any]:
    _recover_stale_chunk_assembly(upload_id, user_id)
    session = get_chunk_upload(upload_id, user_id)
    if not session:
        raise ValueError("Upload session not found or access denied.")
    session_dir = _chunk_session_dir(upload_id)
    received_indexes = []
    if session_dir.exists():
        for path in session_dir.glob("chunk-*.part"):
            try:
                received_indexes.append(int(path.stem.split("-")[1]))
            except (IndexError, ValueError):
                continue
    received_indexes.sort()
    return {
        "upload_id": upload_id,
        "status": session["status"],
        "original_name": session["original_name"],
        "total_size": session["total_size"],
        "received_size": sum((session_dir / f"chunk-{index:010d}.part").stat().st_size for index in received_indexes
                             if (session_dir / f"chunk-{index:010d}.part").exists()),
        "chunk_count": session["chunk_count"],
        "received_chunks": received_indexes,
        "missing_chunks": [index for index in range(session["chunk_count"]) if index not in received_indexes],
        "final_saved_name": session["final_saved_name"],
        "upload_record_id": session["upload_record_id"],
        "last_error": session["last_error"],
        "expires_at": session["expires_at"],
    }


def cancel_chunk_upload(upload_id: str, user_id: int) -> bool:
    session = get_chunk_upload(upload_id, user_id)
    if not session or session["status"] != "IN_PROGRESS":
        return False
    shutil.rmtree(_chunk_session_dir(upload_id), ignore_errors=True)
    conn = database.get_db_connection()
    try:
        conn.execute("DELETE FROM chunk_upload_parts WHERE upload_id = ?", (upload_id,))
        conn.execute("UPDATE chunk_uploads SET status = 'CANCELLED' WHERE upload_id = ?", (upload_id,))
        conn.commit()
    finally:
        conn.close()
    return True


def prepare_chunk_upload_completion(upload_id: str, user_id: int) -> Dict[str, Any]:
    _recover_stale_chunk_assembly(upload_id, user_id)
    session = get_chunk_upload(upload_id, user_id)
    if not session:
        raise ValueError("Upload session not found or access denied.")
    if session["status"] == "COMPLETED":
        return {"status": "COMPLETED", "started": False}
    if session["status"] == "ASSEMBLING":
        return {"status": "ASSEMBLING", "started": False}
    if session["status"] != "IN_PROGRESS":
        raise ValueError("Upload session is no longer active.")
    status = get_chunk_status(upload_id, user_id)
    if status["missing_chunks"]:
        raise ValueError("Upload is incomplete. Missing " + str(len(status["missing_chunks"])) + " chunk(s).")
    if status["received_size"] != session["total_size"]:
        raise ValueError("Upload size mismatch. Please retry the missing chunks.")

    if shutil.disk_usage(database.UPLOAD_DIR).free < session["total_size"]:
        raise OSError("Insufficient disk space to assemble the uploaded file.")
    conn = database.get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        part_count = conn.execute(
            "SELECT COUNT(*) FROM chunk_upload_parts WHERE upload_id = ?",
            (upload_id,),
        ).fetchone()[0]
        if part_count != session["chunk_count"]:
            raise ValueError("Chunk integrity records are incomplete. Re-upload the missing chunks.")
        cursor = conn.execute(
            """
            UPDATE chunk_uploads
            SET status = 'ASSEMBLING', last_error = NULL, updated_at = CURRENT_TIMESTAMP
            WHERE upload_id = ? AND user_id = ? AND status = 'IN_PROGRESS'
            """,
            (upload_id, user_id),
        )
        conn.commit()
        return {
            "status": "ASSEMBLING" if cursor.rowcount else "IN_PROGRESS",
            "started": bool(cursor.rowcount),
        }
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def complete_chunk_upload(upload_id: str, user_id: int, already_claimed: bool = False) -> Dict[str, Any]:
    session = get_chunk_upload(upload_id, user_id)
    if not session:
        raise ValueError("Upload session not found or access denied.")
    if session["status"] == "COMPLETED" and session["final_saved_name"]:
        stored_upload = database.get_user_upload(user_id, session["final_saved_name"])
        if not stored_upload:
            raise ValueError("The completed upload record is unavailable.")
        return {
            "success": True,
            "id": stored_upload["id"],
            "upload_id": upload_id,
            "original_name": stored_upload["original_name"],
            "saved_name": stored_upload["saved_name"],
            "size_bytes": stored_upload["file_size"],
            "processing_status": stored_upload["processing_status"],
            "row_count": stored_upload["row_count"],
            "column_count": stored_upload["column_count"],
            "column_names": stored_upload["column_names"],
            "summary": stored_upload.get("summary"),
            "checksum": stored_upload["checksum"],
        }
    if already_claimed:
        if session["status"] != "ASSEMBLING":
            raise ValueError("Upload assembly is no longer active.")
    else:
        claim = prepare_chunk_upload_completion(upload_id, user_id)
        if not claim["started"]:
            raise ValueError("Upload assembly has already started.")
        session = get_chunk_upload(upload_id, user_id)
        if not session:
            raise ValueError("Upload session not found or access denied.")

    session_dir = _chunk_session_dir(upload_id)
    saved_name = f"{user_id}/{uuid.uuid4().hex}.{session['extension']}"
    user_dir = _user_storage_dir(user_id)
    final_path = user_dir / Path(saved_name).name
    assembly_path = user_dir / f".{upload_id}.{session['extension']}"
    digest = hashlib.sha256()
    conn = database.get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        current = conn.execute(
            "SELECT status FROM chunk_uploads WHERE upload_id = ? AND user_id = ?",
            (upload_id, user_id),
        ).fetchone()
        if not current or current["status"] != "ASSEMBLING":
            raise ValueError("Upload session is already being completed.")
        parts = conn.execute(
            "SELECT chunk_index, chunk_size, checksum FROM chunk_upload_parts WHERE upload_id = ?",
            (upload_id,),
        ).fetchall()
        if len(parts) != session["chunk_count"]:
            raise ValueError("Chunk integrity metadata is incomplete. Please retry missing chunks.")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    part_metadata = {row["chunk_index"]: dict(row) for row in parts}
    try:
        bytes_since_heartbeat = 0
        with assembly_path.open("xb") as destination:
            for index in range(session["chunk_count"]):
                chunk_path = session_dir / f"chunk-{index:010d}.part"
                expected_part = part_metadata[index]
                if (
                    not chunk_path.is_file()
                    or chunk_path.stat().st_size != expected_part["chunk_size"]
                    or _sha256(chunk_path) != expected_part["checksum"]
                ):
                    raise ValueError(f"Chunk {index} failed integrity verification.")
                with chunk_path.open("rb") as source:
                    for block in iter(lambda: source.read(1024 * 1024), b""):
                        digest.update(block)
                        destination.write(block)
                        bytes_since_heartbeat += len(block)
                        if bytes_since_heartbeat >= 64 * 1024 * 1024:
                            _touch_chunk_assembly(assembly_path)
                            bytes_since_heartbeat = 0
        checksum = digest.hexdigest()
        final_size = assembly_path.stat().st_size
        if final_size != session["total_size"]:
            raise ValueError("Final file size verification failed.")
        if final_size > get_max_upload_bytes():
            raise ValueError("File exceeds the configured 4 GB upload limit.")

        processing_status, row_count, column_count, column_names, summary = _inspect_file(
            assembly_path, session["extension"]
        )
        os.replace(assembly_path, final_path)
        upload_id_db = database.log_upload(
            original_name=session["original_name"],
            saved_name=saved_name,
            file_size=final_size,
            user_id=user_id,
            mime_type=mimetypes.guess_type(session["original_name"])[0] or "application/octet-stream",
            processing_status=processing_status,
            row_count=row_count,
            column_count=column_count,
            column_names=column_names,
            summary=summary,
            checksum=checksum,
        )
    except Exception as error:
        final_path.unlink(missing_ok=True)
        assembly_path.unlink(missing_ok=True)
        safe_error = (
            str(error)[:1000]
            if isinstance(error, ValueError)
            else "Storage or file processing failed. Retry after checking available disk space."
        )
        conn = database.get_db_connection()
        try:
            conn.execute(
                """
                UPDATE chunk_uploads
                SET status = 'IN_PROGRESS', last_error = ?, updated_at = CURRENT_TIMESTAMP
                WHERE upload_id = ? AND status = 'ASSEMBLING'
                """,
                (safe_error, upload_id),
            )
            conn.commit()
        finally:
            conn.close()
        raise

    conn = database.get_db_connection()
    try:
        conn.execute(
            """
            UPDATE chunk_uploads
            SET status = 'COMPLETED', final_saved_name = ?, checksum = ?,
                upload_record_id = ?, updated_at = CURRENT_TIMESTAMP
            WHERE upload_id = ?
            """,
            (saved_name, checksum, upload_id_db, upload_id),
        )
        conn.commit()
    finally:
        conn.close()
    shutil.rmtree(session_dir, ignore_errors=True)
    return {
        "success": True,
        "id": upload_id_db,
        "upload_id": upload_id,
        "original_name": session["original_name"],
        "saved_name": saved_name,
        "size_bytes": final_size,
        "processing_status": processing_status,
        "row_count": row_count,
        "column_count": column_count,
        "column_names": column_names,
        "summary": summary,
        "checksum": checksum,
    }


def save_dataset_upload(file: Any, user_id: int) -> Dict[str, Any]:
    """Validates, stores, and records an upload under a random server-side key."""
    raw_name = str(getattr(file, "filename", "") or "")
    basename = raw_name.replace("\\", "/").rsplit("/", 1)[-1]
    safe_name = secure_filename(basename)
    if not safe_name or "." not in safe_name:
        raise ValueError("Please choose a valid file name.")
    extension = _extension(safe_name)
    if extension not in ALLOWED_EXTENSIONS:
        raise ValueError("This file type is not supported.")
    supplied_mime = str(getattr(file, "mimetype", "") or "").lower()
    if supplied_mime and supplied_mime not in ALLOWED_MIME_TYPES[extension]:
        raise ValueError("The uploaded file's MIME type does not match its extension.")

    database.UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    saved_name = f"{user_id}/{uuid.uuid4().hex}.{extension}"
    user_dir = _user_storage_dir(user_id)
    final_path = user_dir / Path(saved_name).name
    temporary_path = user_dir / f".{uuid.uuid4().hex}.{extension}"
    try:
        file.save(temporary_path)
        file_size = temporary_path.stat().st_size
        max_size = get_max_upload_bytes()
        if file_size <= 0:
            raise ValueError("The uploaded file is empty.")
        if file_size > max_size:
            raise ValueError(f"File too large (maximum {max_size // (1024 * 1024)} MB).")

        processing_status, row_count, column_count, column_names, summary = _inspect_file(temporary_path, extension)
        checksum = _sha256(temporary_path)
        os.replace(temporary_path, final_path)
        upload_id = database.log_upload(
            original_name=safe_name,
            saved_name=saved_name,
            file_size=file_size,
            user_id=user_id,
            mime_type=(mimetypes.guess_type(safe_name)[0] or "application/octet-stream"),
            processing_status=processing_status,
            row_count=row_count,
            column_count=column_count,
            column_names=column_names,
            summary=summary,
            checksum=checksum,
        )
        return {
            "id": upload_id,
            "original_name": safe_name,
            "saved_name": saved_name,
            "size_bytes": file_size,
            "mime_type": (mimetypes.guess_type(safe_name)[0] or "application/octet-stream"),
            "processing_status": processing_status,
            "row_count": row_count,
            "column_count": column_count,
            "column_names": column_names,
            "summary": summary,
            "checksum": checksum,
        }
    except Exception:
        temporary_path.unlink(missing_ok=True)
        final_path.unlink(missing_ok=True)
        raise
