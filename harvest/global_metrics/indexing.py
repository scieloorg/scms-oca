import csv
import hashlib
import io
import json
import logging
from contextlib import closing
from datetime import date, datetime
from pathlib import Path

from django.conf import settings
from opensearchpy.helpers import streaming_bulk
from python_calamine import CalamineError, CalamineWorkbook
from slugify import slugify

from harvest.global_metrics.constants import (
    GLOBAL_METRICS_CSV_DELIMITER,
    GLOBAL_METRICS_REQUIRED_COLUMNS,
    SUPPORTED_EXTENSIONS,
)
from harvest.global_metrics.parsing import as_values, issn_terms
from search_gateway.client import get_opensearch_client
from search_gateway.opensearch import OpenSearchIndexClient

logger = logging.getLogger(__name__)


class GlobalMetricsIndexingError(Exception):
    """Raised when a global metrics upload file cannot be indexed."""


class ImportStats:
    def __init__(self):
        self.rows_read = 0
        self.indexed = 0
        self.failed = 0
        self.errors = []


def index_file_obj(
    file_obj,
    file_name,
    index_name=None,
    chunk_size=None,
    required_columns=None,
):
    return index_prepared_rows(
        rows=iter_file_rows(
            file_obj=file_obj,
            file_name=file_name,
            required_columns=required_columns,
        ),
        file_name=file_name,
        extension=_get_supported_extension(file_name),
        index_name=index_name,
        chunk_size=chunk_size,
    )


def iter_file_rows(file_obj, file_name, required_columns=None):
    extension = _get_supported_extension(file_name)
    required_columns = required_columns or GLOBAL_METRICS_REQUIRED_COLUMNS
    file_obj.seek(0)

    if extension == ".csv":
        yield from _iter_csv_rows(file_obj, required_columns=required_columns)
    elif extension == ".xlsx":
        yield from _iter_xlsx_rows(file_obj, required_columns=required_columns)


def validate_file_obj(file_obj, file_name):
    with closing(iter_file_rows(file_obj, file_name)) as rows:
        if next(rows, None) is None:
            raise GlobalMetricsIndexingError(
                "O arquivo não contém linhas de dados para importação."
            )


def index_prepared_rows(
    rows,
    file_name,
    extension,
    index_name=None,
    chunk_size=None,
):
    index_name = index_name or settings.GLOBAL_METRICS_FILE_UPLOAD_OPENSEARCH_INDEX
    chunk_size = chunk_size or settings.GLOBAL_METRICS_FILE_UPLOAD_BULK_CHUNK_SIZE
    extension = extension.lstrip(".")
    client = get_opensearch_client()
    if client is None:
        raise GlobalMetricsIndexingError("Cliente OpenSearch não configurado.")

    stats = ImportStats()
    actions = _iter_bulk_actions(
        rows=rows,
        index_name=index_name,
        source_file=file_name,
        extension=extension,
        stats=stats,
    )

    for ok, result in streaming_bulk(
        client=client,
        actions=actions,
        chunk_size=chunk_size,
        raise_on_error=False,
        raise_on_exception=False,
    ):
        if ok:
            stats.indexed += 1
            continue

        stats.failed += 1
        error = _format_bulk_error(result)
        _append_error(stats=stats, error=error)
        _index_upload_error(
            client=client,
            source_file=file_name,
            source_format=extension,
            target_index=index_name,
            result=result,
            message=error,
        )

    return stats


def _get_supported_extension(file_name):
    extension = Path(file_name).suffix.lower()
    if extension not in SUPPORTED_EXTENSIONS:
        raise GlobalMetricsIndexingError("Formato não suportado. Envie um arquivo .csv ou .xlsx.")

    return extension


def _iter_csv_rows(file_obj, required_columns):
    wrapper = io.TextIOWrapper(file_obj, encoding="utf-8-sig", newline="")

    try:
        reader = csv.reader(wrapper, delimiter=GLOBAL_METRICS_CSV_DELIMITER)
        headers = next(reader, None)
        if headers is None:
            raise GlobalMetricsIndexingError("O arquivo CSV está vazio.")

        yield from _iter_data_rows(headers=headers, rows=reader, required_columns=required_columns)
    except UnicodeDecodeError as exc:
        raise GlobalMetricsIndexingError("O arquivo CSV não pôde ser lido como UTF-8.") from exc
    except csv.Error as exc:
        raise GlobalMetricsIndexingError(f"Falha ao ler CSV: {exc}") from exc
    finally:
        # Evita que o fechamento do TextIOWrapper feche o arquivo subjacente do upload.
        wrapper.detach()


def _iter_xlsx_rows(file_obj, required_columns):
    source = _get_file_path(file_obj) or file_obj

    try:
        with CalamineWorkbook.from_object(source) as workbook:
            worksheet = workbook.get_sheet_by_index(0)
            # O iterador do Calamine falha se a planilha não contém células.
            if not worksheet.height:
                raise GlobalMetricsIndexingError("O arquivo XLSX está vazio.")

            rows = worksheet.iter_rows()
            headers = next(rows)
            yield from _iter_data_rows(headers=headers, rows=rows, required_columns=required_columns)
    except (CalamineError, OSError) as exc:
        raise GlobalMetricsIndexingError(f"Falha ao ler XLSX com python-calamine: {exc}") from exc


def _get_file_path(file_obj):
    inner_file = getattr(file_obj, "file", None)
    for source in (file_obj, inner_file):
        if source is not None and hasattr(source, "temporary_file_path"):
            return source.temporary_file_path()

    # Uploads em memória não gravados ainda não têm caminho válido em disco.
    if not getattr(file_obj, "_committed", True):
        return None

    for candidate in (
        getattr(file_obj, "path", None),
        getattr(inner_file, "name", None),
        getattr(file_obj, "name", None),
    ):
        if candidate and Path(candidate).is_absolute():
            return candidate

    return None


def _iter_data_rows(headers, rows, required_columns=None):
    normalized_headers = _normalize_headers(headers=headers)
    _validate_required_columns(normalized_headers, required_columns)
    for row_number, row in enumerate(rows, start=2):
        if not any(_has_value(value) for value in row):
            continue
        yield row_number, _row_to_dict(headers=normalized_headers, row=row)


def _validate_required_columns(headers, required_columns):
    if not required_columns:
        return

    missing = sorted(set(required_columns) - set(headers))
    if missing:
        missing_columns = ", ".join(missing)
        raise GlobalMetricsIndexingError(
            f"O arquivo não contém as colunas obrigatórias: {missing_columns}."
        )


def _iter_bulk_actions(
    rows,
    index_name,
    source_file,
    extension,
    stats,
):
    for row_number, raw_data in rows:
        stats.rows_read += 1
        document_id = _build_document_id(raw_data)
        yield {
            "_op_type": "index",
            "_index": index_name,
            "_id": document_id,
            "_source": {
                "source_file": source_file,
                "source_format": extension,
                "row_number": row_number,
                "raw_data": _raw_data_for_index(raw_data),
            },
        }


def _raw_data_for_index(raw_data):
    document = dict(raw_data)
    document["issns"] = issn_terms(as_values(raw_data.get("issns")))
    return document


def _normalize_headers(headers):
    headers = list(headers)
    if not any(_has_value(header) for header in headers):
        raise GlobalMetricsIndexingError("O arquivo precisa conter uma linha de cabeçalho.")

    normalized_headers = []
    seen = {}
    for index, header in enumerate(headers, start=1):
        header_name = _serialize_value(header)
        header_name = str(header_name).strip() if header_name is not None else ""
        normalized = slugify(header_name, separator="_") or f"column_{index}"
        count = seen.get(normalized, 0) + 1
        seen[normalized] = count
        if count > 1:
            normalized = f"{normalized}_{count}"
        normalized_headers.append(normalized)

    return normalized_headers


def _row_to_dict(headers, row):
    values = list(row)
    document = {}
    for index, header in enumerate(headers):
        value = values[index] if index < len(values) else None
        value = _serialize_value(value)
        if value is not None:
            document[header] = value
    return document


def _serialize_value(value):
    if value is None:
        return None
    if isinstance(value, str):
        value = value.strip()
        return value or None
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return value


def _build_document_id(raw_data):
    base_id = raw_data.get("baseid")
    year = raw_data.get("year")
    if base_id and year:
        return f"{base_id}-{year}"

    payload = json.dumps(raw_data, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _has_value(value):
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    return True


def _format_bulk_error(result):
    try:
        action_result = next(iter(result.values()))
        document_id = action_result.get("_id")
        error = action_result.get("error")
        return f"{document_id}: {error}"
    except Exception:
        return str(result)


def _index_upload_error(
    client,
    source_file,
    source_format,
    target_index,
    result,
    message,
):
    action_result = next(iter(result.values())) if isinstance(result, dict) else {}
    OpenSearchIndexClient(client=client).index_error(
        component="harvest.global_metrics",
        operation="upload_indexing",
        message=message,
        error_type="BulkIndexFailure",
        context={
            "source_file": source_file,
            "source_format": source_format,
            "target_index": target_index,
            "document_id": action_result.get("_id"),
            "bulk_result": result,
        },
        error_index_name=settings.GLOBAL_METRICS_UPLOAD_ERROR_INDEX,
    )


def _append_error(stats, error):
    logger.warning("Falha ao indexar linha de upload de métricas globais: %s", error)
    if len(stats.errors) < 10:
        stats.errors.append(error)
