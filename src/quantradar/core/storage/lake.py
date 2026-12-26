"""Parquet data lake (partitioned by dataset/symbol) queried through DuckDB.

Writes are append-only: every write adds new part files (written to a temp name, then renamed, so a
crash never leaves a torn file in the dataset). Partition values are encoded reversibly into directory
names, and the original value is ALSO kept as a column inside every file; queries read the column, so
symbols such as ``BTC/USD``, ``^GSPC`` or ``ES=F`` round-trip exactly. Directories only prune reads.
Readers that need "latest revision as of T" do it in SQL (see ``data_hub.pit_store``).
"""

from __future__ import annotations

import os
import string
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import duckdb
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

from quantradar.core.ids import new_ulid

_SAFE = frozenset(string.ascii_letters + string.digits + "-_.")


def encode_partition(value: str) -> str:
    """Filesystem-safe, reversible: ``[A-Za-z0-9._-]`` kept (a leading ``.`` is escaped), all else ``~XX``."""
    if value == "":
        raise ValueError("empty partition value")
    out = []
    for i, ch in enumerate(value):
        if ch in _SAFE and not (i == 0 and ch == "."):
            out.append(ch)
        else:
            out.extend(f"~{b:02X}" for b in ch.encode("utf-8"))
    return "".join(out)


def decode_partition(text: str) -> str:
    raw, i = bytearray(), 0
    while i < len(text):
        if text[i] == "~":
            raw.append(int(text[i + 1 : i + 3], 16))
            i += 3
        else:
            raw.extend(text[i].encode())
            i += 1
    return raw.decode("utf-8")


def _fsync(path: Path) -> None:
    """fsync a file or a directory (directories: best effort, not every platform supports it)."""
    flags = os.O_RDONLY | (getattr(os, "O_DIRECTORY", 0) if path.is_dir() else 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        if path.is_dir():
            return
        raise
    try:
        os.fsync(fd)
    except OSError:
        if not path.is_dir():
            raise
    finally:
        os.close(fd)


def _sql_str(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


LAKE_DIR = "lake"  # in a data directory


class Lake:
    def __init__(self, root: Path | str) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def dataset_dir(self, dataset: str) -> Path:
        if not dataset.replace("_", "").isalnum():
            raise ValueError(f"invalid dataset name {dataset!r}")
        return self.root / dataset

    def exists(self, dataset: str) -> bool:
        return any(self.dataset_dir(dataset).rglob("*.parquet"))

    def write(self, dataset: str, df: pd.DataFrame, *, partition_cols: Sequence[str] = ("symbol",)) -> list[Path]:
        if df.empty:
            return []
        base = self.dataset_dir(dataset)
        written: list[Path] = []
        groups = df.groupby(list(partition_cols), dropna=False) if partition_cols else [((), df)]
        for keys, part in groups:
            key_tuple = keys if isinstance(keys, tuple) else (keys,)
            sub = base
            for col, val in zip(partition_cols, key_tuple, strict=True):
                sub = sub / f"{col}={encode_partition(str(val))}"
            sub.mkdir(parents=True, exist_ok=True)
            final = sub / f"part-{new_ulid()}.parquet"
            tmp = final.with_name(final.name + ".tmp")
            pq.write_table(pa.Table.from_pandas(part, preserve_index=False), tmp)
            _fsync(tmp)  # the bytes are on disk before the name is, so a power loss cannot leave an empty part
            os.replace(tmp, final)  # atomic: readers only ever see complete files
            _fsync(sub)  # and the rename itself is durable
            written.append(final)
        return written

    def values(self, dataset: str, column: str = "symbol") -> list[str]:
        """What a dataset is partitioned into: the symbols it holds, say."""
        found = self.dataset_dir(dataset).glob(f"{column}=*")
        return sorted(decode_partition(d.name.partition("=")[2]) for d in found if any(d.glob("*.parquet")))

    def partition_dirs(self, dataset: str, partitions: Mapping[str, Sequence[str]] | None = None) -> list[Path]:
        """Directories holding the requested partitions (one partition column), or the dataset root."""
        base = self.dataset_dir(dataset)
        if not partitions:
            return [base] if base.exists() else []
        if len(partitions) != 1:
            raise ValueError("partition filters support one partition column")
        col, values = next(iter(partitions.items()))
        dirs = [base / f"{col}={encode_partition(str(v))}" for v in dict.fromkeys(values)]
        return [d for d in dirs if any(d.glob("*.parquet"))]

    def query(
        self,
        sql: str,
        params: Sequence[Any] | None = None,
        *,
        datasets: Sequence[str] = (),
        partitions: Mapping[str, Mapping[str, Sequence[str]]] | None = None,
    ) -> pd.DataFrame:
        """Run SQL with each named dataset exposed as a view of the same name (plus a ``filename`` column)."""
        con = duckdb.connect()
        try:
            con.execute("SET TimeZone='UTC'")
            for ds in datasets:
                dirs = self.partition_dirs(ds, (partitions or {}).get(ds))
                if not dirs:
                    raise FileNotFoundError(f"dataset {ds!r} has no data under {self.root}")
                globs = ", ".join(_sql_str((d / "**" / "*.parquet").as_posix()) for d in dirs)
                # ds is validated alphanumeric; path literals are quote-escaped; values go through params.
                opts = "hive_partitioning=false, union_by_name=true, filename=true"
                con.execute(f"CREATE VIEW {ds} AS SELECT * FROM read_parquet([{globs}], {opts})")  # noqa: S608
            return con.execute(sql, list(params or [])).df()
        finally:
            con.close()
