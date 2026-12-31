from unittest.mock import Mock, patch

from django.conf import settings
from django.utils import timezone

from etl.models import EtlItemProcess, EtlPipelineConfig, EtlResult, EtlStatus
from etl.services import enqueue_etl_item, process_pending_items
from etl.tests.base import EtlTestCase
from harvest.bronze_transform import _enqueue_transformed_bronze
from harvest.harvesters.openalex import index_openalex_batch

SCIELO_ID = "S0034-71672025000400101"
OPENALEX_ID = "https://openalex.org/W4413978053"
DOI = "10.1590/0034-7167.202578supl101"
TITLE = "Ethical dilemmas in nursing professionals' work"
UPDATED_TITLE = "Updated ethical dilemmas in nursing work"
VOLUME = "78"
ISSUE = "4"
UPDATED_VOLUME = "79"
UPDATED_ISSUE = "5"
ISSNS = ["0034-7167", "1984-0446"]
UPDATED_CITATION_COUNT = 17


def _as_list(value):
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def _bronze_document(title, volume=VOLUME, issue=ISSUE):
    return {
        "code": SCIELO_ID,
        "collection": "rve",
        "type": "research-article",
        "title": title,
        "publication_year": "2025",
        "language": "en",
        "ids": {"doi": DOI},
        "journal_title": "Revista Brasileira de Enfermagem",
        "biblio": {
            "volume": volume,
            "issue": issue,
            "first_page": "2",
            "last_page": "1",
        },
        "sources": [
            {
                "title": "Revista Brasileira de Enfermagem",
                "type": "journal",
                "issns": ISSNS,
            }
        ],
    }


def _openalex_document(
    openalex_id=OPENALEX_ID,
    title=TITLE,
    volume=VOLUME,
    issue=ISSUE,
    citation_count=UPDATED_CITATION_COUNT,
):
    return {
        "doc_id": openalex_id,
        "openalex_id": openalex_id,
        "type": "article",
        "title": title,
        "doi": DOI,
        "publication_year": 2025,
        "volume": volume,
        "issue": issue,
        "biblio": {"volume": volume, "issue": issue},
        "citation_count": citation_count,
        "ids": {"doi": DOI, "openalex": openalex_id},
        "source": {
            "title": "Revista Brasileira de Enfermagem",
            "type": "journal",
            "issns": ISSNS,
        },
        "oca_data": {
            "scope": ["openalex"],
            "openalex": {"ids": [openalex_id]},
        },
    }


def _pipeline_client(bronze_index, openalex_index, bronze, openalex):
    opensearch = Mock()
    opensearch.bulk.return_value = {"errors": False, "items": []}
    opensearch.scroll.return_value = {"_scroll_id": "scroll-1", "hits": {"hits": []}}
    opensearch.delete_by_query.return_value = {"deleted": 1}

    def search(index, body=None, scroll=None, **kwargs):
        if index == bronze_index:
            return {
                "_scroll_id": "scroll-1",
                "hits": {"hits": [{"_id": SCIELO_ID, "_source": bronze}]},
            }
        if index == openalex_index:
            return {
                "hits": {"hits": [{"_id": OPENALEX_ID, "_source": openalex}]}
            }
        return {"hits": {"hits": []}}

    opensearch.search.side_effect = search
    client = Mock()
    client.client = opensearch
    client.index_exists.return_value = True
    client.ensure_rollover_index.return_value = (
        f"{settings.ETL_SILVER_INDEX_PATTERN}-000001"
    )
    client.rollover.return_value = None
    # A busca da coleta volta vazia: a mescla apagou o registro OpenAlex.
    client.find_document_indices.return_value = {}
    return client, opensearch


def _indexed_documents(bulk):
    documents = []
    for call in bulk.call_args_list:
        body = call.kwargs["body"]
        for offset in range(0, len(body), 2):
            documents.append((body[offset]["index"], body[offset + 1]))
    return documents


class OpenAlexUpdateRemergeTests(EtlTestCase):
    def _find_stored_document_indices(self, index, doc_ids):
        return {
            doc_id: index_name
            for index_name, doc_id in self.stored
            if doc_id in doc_ids
        }

    def _store_bulk_documents(self, body):
        for offset in range(0, len(body), 2):
            action, payload = body[offset], body[offset + 1]
            target = action["index"]
            index_name = (
                self.write_index
                if target["_index"] == self.write_alias
                else target["_index"]
            )
            self.stored[(index_name, target["_id"])] = payload
        return {"errors": False, "items": []}

    def test_updated_merged_work_is_reindexed_and_merged_again(self):
        bronze_index = settings.ETL_INPUT_SCIELO_ARTICLES
        openalex_index = EtlPipelineConfig.objects.get_enabled_by_name("article").openalex_index
        bronze = _bronze_document(TITLE)
        updated_openalex = _openalex_document(
            title=UPDATED_TITLE,
            volume=UPDATED_VOLUME,
            issue=UPDATED_ISSUE,
        )
        item = EtlItemProcess.objects.create(
            source_index=bronze_index,
            external_id=SCIELO_ID,
            document_type="article",
            publication_year=2025,
            status=EtlStatus.SUCCESS,
            result=EtlResult.MERGED,
            has_openalex_match=True,
            openalex_match_ids=[OPENALEX_ID],
            processed_at=timezone.now(),
            error="old error",
        )

        client, opensearch = _pipeline_client(
            bronze_index,
            openalex_index,
            bronze,
            updated_openalex,
        )

        with (
            patch("etl.pipeline.OpenSearchClient", return_value=client),
            patch("etl.deduplicator.openalex.OpenSearchClient", return_value=client),
        ):
            indexed = index_openalex_batch(client, [(OPENALEX_ID, updated_openalex)])

            self.assertEqual(indexed, 1)
            opensearch.search.assert_not_called()
            client.find_document_indices.assert_called_once_with(
                f"{settings.ETL_OPENALEX_ONLY_INDEX_PATTERN}-*",
                {OPENALEX_ID},
            )
            action, source = _indexed_documents(opensearch.bulk)[0]
            self.assertEqual(
                action,
                {
                    "_index": settings.ETL_OPENALEX_ONLY_WRITE_ALIAS,
                    "_id": OPENALEX_ID,
                },
            )
            self.assertEqual(source["openalex_id"], OPENALEX_ID)
            self.assertEqual(source["title"], UPDATED_TITLE)
            self.assertEqual(source["volume"], UPDATED_VOLUME)
            self.assertEqual(source["issue"], UPDATED_ISSUE)
            self.assertEqual(source["citation_count"], UPDATED_CITATION_COUNT)
            self.assertEqual(
                [item[0]["_index"] for item in _indexed_documents(opensearch.bulk)],
                [settings.ETL_OPENALEX_ONLY_WRITE_ALIAS],
            )
            item.refresh_from_db()
            self.assertEqual(item.status, EtlStatus.PENDING)
            self.assertEqual(item.result, "")
            self.assertIsNone(item.error)
            self.assertIsNone(item.processed_at)
            self.assertEqual(item.openalex_match_ids, [OPENALEX_ID])

            process_pending_items(limit=10)

        item.refresh_from_db()
        self.assertIsNone(item.error)
        self.assertEqual(item.status, EtlStatus.SUCCESS)
        self.assertEqual(item.result, EtlResult.MERGED)
        self.assertEqual(item.openalex_match_ids, [OPENALEX_ID])
        opensearch.delete_by_query.assert_called()
        delete_call = opensearch.delete_by_query.call_args.kwargs
        self.assertEqual(
            delete_call["index"],
            f"{settings.ETL_OPENALEX_ONLY_INDEX_PATTERN}-*",
        )
        self.assertIn(OPENALEX_ID, delete_call["body"]["query"]["ids"]["values"])

        silver_documents = [
            (action, source)
            for action, source in _indexed_documents(opensearch.bulk)
            if action["_index"] == settings.ETL_SILVER_WRITE_ALIAS
        ]
        self.assertEqual(len(silver_documents), 1)
        action, merged = silver_documents[0]
        self.assertEqual(action["_id"], SCIELO_ID)
        self.assertEqual(
            merged["metrics"]["received_citations"]["total"],
            UPDATED_CITATION_COUNT,
        )
        self.assertIn(OPENALEX_ID, _as_list(merged["ids"]["openalex"]))
        self.assertIn("openalex", merged["oca_data"]["scope"])

    def test_updated_scielo_document_is_requeued_and_merged_again(self):
        bronze_index = settings.ETL_INPUT_SCIELO_ARTICLES
        openalex_index = EtlPipelineConfig.objects.get_enabled_by_name("article").openalex_index
        updated_bronze = _bronze_document(
            UPDATED_TITLE,
            volume=UPDATED_VOLUME,
            issue=UPDATED_ISSUE,
        )
        openalex = _openalex_document()
        item = enqueue_etl_item(
            source_index=bronze_index,
            external_id=SCIELO_ID,
            source_payload=_bronze_document(TITLE),
        )
        item.mark_success(
            EtlResult.MERGED,
            has_openalex_match=True,
            openalex_match_ids=[OPENALEX_ID],
        )
        item.error = "old error"
        item.save(update_fields=["error", "updated_at"])

        bronze_client = Mock()
        bronze_client.get.return_value = {"_source": updated_bronze}
        client, opensearch = _pipeline_client(
            bronze_index,
            openalex_index,
            updated_bronze,
            openalex,
        )

        with patch("harvest.bronze_transform.client", bronze_client):
            enqueued = _enqueue_transformed_bronze(bronze_index, SCIELO_ID)

        self.assertTrue(enqueued)
        item.refresh_from_db()
        self.assertEqual(item.status, EtlStatus.PENDING)
        self.assertEqual(item.result, "")
        self.assertFalse(item.has_openalex_match)
        self.assertEqual(item.openalex_match_ids, [])
        self.assertIsNone(item.error)
        self.assertIsNone(item.processed_at)
        self.assertEqual(item.pid_v2, SCIELO_ID)

        with (
            patch("etl.pipeline.OpenSearchClient", return_value=client),
            patch("etl.deduplicator.openalex.OpenSearchClient", return_value=client),
        ):
            process_pending_items(limit=10)

        item.refresh_from_db()
        self.assertIsNone(item.error)
        self.assertEqual(item.status, EtlStatus.SUCCESS)
        self.assertEqual(item.result, EtlResult.MERGED)
        self.assertTrue(item.has_openalex_match)
        self.assertEqual(item.openalex_match_ids, [OPENALEX_ID])
        opensearch.delete_by_query.assert_called()

        action, merged = _indexed_documents(opensearch.bulk)[0]
        self.assertEqual(action["_index"], settings.ETL_SILVER_WRITE_ALIAS)
        self.assertEqual(action["_id"], SCIELO_ID)
        self.assertEqual(merged["title"], UPDATED_TITLE)
        self.assertEqual(merged["biblio"]["volume"], UPDATED_VOLUME)
        self.assertEqual(merged["biblio"]["issue"], UPDATED_ISSUE)
        self.assertEqual(
            merged["metrics"]["received_citations"]["total"],
            UPDATED_CITATION_COUNT,
        )
        self.assertIn(OPENALEX_ID, _as_list(merged["ids"]["openalex"]))
        self.assertIn("scielo", merged["oca_data"]["scope"])
        self.assertIn("openalex", merged["oca_data"]["scope"])

    def test_same_openalex_document_indexed_on_000002_then_updated(self):
        openalex_id = "https://openalex.org/W4413979001"
        previous_index = f"{settings.ETL_OPENALEX_ONLY_INDEX_PATTERN}-000002"
        current_write_index = f"{settings.ETL_OPENALEX_ONLY_INDEX_PATTERN}-000003"
        self.write_alias = settings.ETL_OPENALEX_ONLY_WRITE_ALIAS
        self.write_index = previous_index
        self.stored = {}

        opensearch = Mock()
        opensearch.bulk.side_effect = self._store_bulk_documents
        client = Mock()
        client.client = opensearch
        client.find_document_indices.side_effect = self._find_stored_document_indices
        first_document = _openalex_document(
            openalex_id=openalex_id,
            title=TITLE,
            volume="78",
            issue="4",
        )

        index_openalex_batch(client, [(openalex_id, first_document)])

        self.assertEqual(list(self.stored), [(previous_index, openalex_id)])
        self.assertEqual(self.stored[(previous_index, openalex_id)]["title"], TITLE)
        self.assertEqual(self.stored[(previous_index, openalex_id)]["volume"], "78")
        self.assertEqual(self.stored[(previous_index, openalex_id)]["issue"], "4")

        self.write_index = current_write_index
        updated_document = _openalex_document(
            openalex_id=openalex_id,
            title="Nursing work after the OpenAlex update",
            volume="80",
            issue="6",
        )
        index_openalex_batch(client, [(openalex_id, updated_document)])

        remaining = [
            source
            for (_index_name, doc_id), source in self.stored.items()
            if doc_id == openalex_id
        ]
        self.assertEqual(len(self.stored), 1)
        self.assertEqual(len(remaining), 1)
        self.assertEqual(list(self.stored), [(previous_index, openalex_id)])
        updated = remaining[0]
        self.assertEqual(updated["title"], "Nursing work after the OpenAlex update")
        self.assertEqual(updated["volume"], "80")
        self.assertEqual(updated["issue"], "6")
        self.assertEqual(updated["openalex_id"], openalex_id)
        self.assertFalse(EtlItemProcess.objects.exists())

    def test_updated_merged_work_on_previous_index_is_requeued_and_merged_again(self):
        bronze_index = settings.ETL_INPUT_SCIELO_ARTICLES
        openalex_index = EtlPipelineConfig.objects.get_enabled_by_name("article").openalex_index
        previous_index = f"{settings.ETL_OPENALEX_ONLY_INDEX_PATTERN}-000002"
        current_write_index = f"{settings.ETL_OPENALEX_ONLY_INDEX_PATTERN}-000003"
        self.write_alias = settings.ETL_OPENALEX_ONLY_WRITE_ALIAS
        self.write_index = current_write_index
        bronze = _bronze_document(TITLE)
        original_openalex = _openalex_document()
        updated_openalex = _openalex_document(
            title=UPDATED_TITLE,
            volume=UPDATED_VOLUME,
            issue=UPDATED_ISSUE,
        )
        self.stored = {(previous_index, OPENALEX_ID): original_openalex}
        item = EtlItemProcess.objects.create(
            source_index=bronze_index,
            external_id=SCIELO_ID,
            document_type="article",
            publication_year=2025,
            status=EtlStatus.SUCCESS,
            result=EtlResult.MERGED,
            has_openalex_match=True,
            openalex_match_ids=[OPENALEX_ID],
            processed_at=timezone.now(),
            error="old error",
        )

        harvest_opensearch = Mock()
        harvest_opensearch.bulk.side_effect = self._store_bulk_documents
        harvest_client = Mock()
        harvest_client.client = harvest_opensearch
        harvest_client.find_document_indices.side_effect = (
            self._find_stored_document_indices
        )

        indexed = index_openalex_batch(
            harvest_client,
            [(OPENALEX_ID, updated_openalex)],
        )

        self.assertEqual(indexed, 1)
        harvest_client.find_document_indices.assert_called_once_with(
            f"{settings.ETL_OPENALEX_ONLY_INDEX_PATTERN}-*",
            {OPENALEX_ID},
        )
        self.assertEqual(list(self.stored), [(previous_index, OPENALEX_ID)])
        stored_document = self.stored[(previous_index, OPENALEX_ID)]
        self.assertEqual(stored_document["title"], UPDATED_TITLE)
        self.assertEqual(stored_document["volume"], UPDATED_VOLUME)
        self.assertEqual(stored_document["issue"], UPDATED_ISSUE)
        self.assertEqual(stored_document["citation_count"], UPDATED_CITATION_COUNT)
        self.assertNotIn((current_write_index, OPENALEX_ID), self.stored)

        item.refresh_from_db()
        self.assertEqual(item.status, EtlStatus.PENDING)
        self.assertEqual(item.result, "")
        self.assertIsNone(item.error)
        self.assertIsNone(item.processed_at)
        self.assertEqual(item.openalex_match_ids, [OPENALEX_ID])

        pipeline_client, opensearch = _pipeline_client(
            bronze_index,
            openalex_index,
            bronze,
            stored_document,
        )
        with (
            patch("etl.pipeline.OpenSearchClient", return_value=pipeline_client),
            patch("etl.deduplicator.openalex.OpenSearchClient", return_value=pipeline_client),
        ):
            process_pending_items(limit=10)

        item.refresh_from_db()
        self.assertIsNone(item.error)
        self.assertEqual(item.status, EtlStatus.SUCCESS)
        self.assertEqual(item.result, EtlResult.MERGED)
        self.assertEqual(item.openalex_match_ids, [OPENALEX_ID])
        opensearch.delete_by_query.assert_called()
        delete_call = opensearch.delete_by_query.call_args.kwargs
        self.assertEqual(
            delete_call["index"],
            f"{settings.ETL_OPENALEX_ONLY_INDEX_PATTERN}-*",
        )
        self.assertIn(OPENALEX_ID, delete_call["body"]["query"]["ids"]["values"])

        silver_documents = [
            (action, source)
            for action, source in _indexed_documents(opensearch.bulk)
            if action["_index"] == settings.ETL_SILVER_WRITE_ALIAS
        ]
        self.assertEqual(len(silver_documents), 1)
        action, merged = silver_documents[0]
        self.assertEqual(action["_id"], SCIELO_ID)
        self.assertEqual(
            merged["metrics"]["received_citations"]["total"],
            UPDATED_CITATION_COUNT,
        )
        self.assertIn(OPENALEX_ID, _as_list(merged["ids"]["openalex"]))
        self.assertIn("openalex", merged["oca_data"]["scope"])
