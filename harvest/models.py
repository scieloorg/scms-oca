"""
Modelos para coleta e armazenamento de dados de múltiplos endpoints.
"""
from pathlib import Path

from django.core.exceptions import ValidationError
from django.db import (
    DEFAULT_DB_ALIAS,
    InterfaceError,
    OperationalError,
    close_old_connections,
    connections,
    models,
    transaction,
)
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from modelcluster.models import ClusterableModel
from wagtail.admin.panels import FieldPanel, InlinePanel
from wagtail.models import ParentalKey

from core.forms import CoreAdminModelForm
from core.models import CommonControlField
from harvest.global_metrics.constants import SUPPORTED_EXTENSIONS
from harvest.global_metrics.indexing import (
    GlobalMetricsIndexingError,
    validate_file_obj,
)
from harvest.storage import global_metrics_upload_path, overwrite_media_storage

DB_FINALIZATION_MAX_ATTEMPTS = 3


class HarvestStatus(models.TextChoices):
    """Status de coleta de dados"""

    PENDING = "pending", _("Pendente")
    IN_PROGRESS = "in_progress", _("Em Progresso")
    SUCCESS = "success", _("Sucesso")
    FAILED = "failed", _("Falhou")


class IndexStatus(models.TextChoices):
    """Status de indexação"""

    PENDING = "pending", _("Pendente")
    IN_PROGRESS = "in_progress", _("Em Progresso")
    SUCCESS = "success", _("Sucesso")
    FAILED = "failed", _("Falhou")


class HarvestModelChoice(models.TextChoices):
    """Tipos de modelo de coleta para associar scripts de transformação"""

    ARTICLE = "HarvestedArticle", "Article"
    PREPRINT = "HarvestedPreprint", "Preprint"
    BOOK = "HarvestedBook", "Book"
    SCIELO_DATA_DATASET = "HarvestedSciELOData_dataset", "SciELO Data - Dataset"
    SCIELO_DATA_DATAVERSE = "HarvestedSciELOData_dataverse", "SciELO Data - Dataverse"


class OpenAlexRequestKind(models.TextChoices):
    """Tipo de requisição HTTP ao snapshot OpenAlex no S3."""

    MANIFEST = "manifest", _("Manifest")
    PART = "part", _("Part")


class GlobalMetricsUploadFile(CommonControlField):
    file = models.FileField(
        _("Arquivo"),
        upload_to=global_metrics_upload_path,
        storage=overwrite_media_storage,
        help_text=_("Arquivo CSV ou XLSX com dados de métricas globais."),
    )
    status = models.BooleanField(
        _("Processado"),
        default=False,
        db_index=True,
        editable=False,
        help_text=_("Indica se o arquivo já foi processado com sucesso."),
    )
    stats = models.JSONField(
        _("Estatísticas"),
        default=dict,
        blank=True,
        help_text=_("Estatísticas da última aplicação das métricas no índice silver."),
    )

    panels = [
        FieldPanel("file"),
        FieldPanel("stats"),
    ]

    class Meta:
        verbose_name = _("Arquivo de métricas globais")
        verbose_name_plural = _("Arquivos de métricas globais")

    base_form_class = CoreAdminModelForm

    def __str__(self):
        return Path(self.file.name).name if self.file else str(self.pk)

    def clean(self):
        super().clean()
        upload = self.file
        if not upload:
            return

        extension = Path(upload.name).suffix.lower()
        if extension not in SUPPORTED_EXTENSIONS:
            raise ValidationError(
                {"file": _("Envie um arquivo com extensão .csv ou .xlsx.")}
            )

        if upload.size == 0:
            raise ValidationError({"file": _("O arquivo enviado está vazio.")})

        if upload._committed and not self._state.adding:
            return

        was_closed = upload.closed
        if was_closed:
            upload.open("rb")

        try:
            validate_file_obj(upload, upload.name)
        except GlobalMetricsIndexingError as exc:
            raise ValidationError({"file": str(exc)}) from exc
        finally:
            if was_closed:
                upload.close()

    def save(self, *args, **kwargs):
        update_fields = kwargs.get("update_fields")
        if update_fields is not None and "file" not in update_fields:
            return super().save(*args, **kwargs)

        replaced_existing = self._reuse_existing_by_filename()
        should_process = self._should_enqueue_processing()
        if should_process or replaced_existing:
            self.status = False
            self.stats = {}

        super().save(*args, **kwargs)

        if should_process or replaced_existing:
            upload_file_id = self.pk

            def enqueue_processing():
                from .tasks import process_global_metrics_upload_file

                process_global_metrics_upload_file.delay(upload_file_id)

            transaction.on_commit(enqueue_processing)

    def _reuse_existing_by_filename(self):
        if not self.file or not self._state.adding:
            return False

        basename = Path(self.file.name).name
        storage_path = global_metrics_upload_path(self, basename)
        existing = (
            type(self)
            .objects.filter(models.Q(file=storage_path) | models.Q(file__endswith=f"/{basename}"))
            .order_by("-updated")
            .first()
        )
        if existing is None:
            return False

        if existing.file and existing.file.name != storage_path:
            existing.file.delete(save=False)

        self.pk = existing.pk
        self.created = existing.created
        if not self.creator_id:
            self.creator = existing.creator
        self._state.adding = False
        return True

    def mark_processed(self):
        connection = connections[self._state.db or DEFAULT_DB_ALIAS]
        if not connection.in_atomic_block:
            close_old_connections()

        previous_status = self.status
        self.status = True

        for attempt in range(1, DB_FINALIZATION_MAX_ATTEMPTS + 1):
            try:
                self.save(update_fields=["status", "updated"])
                return
            except (OperationalError, InterfaceError):
                # A reconexão não pode recuperar uma transação em andamento.
                if (
                    connection.in_atomic_block
                    or attempt == DB_FINALIZATION_MAX_ATTEMPTS
                ):
                    self.status = previous_status
                    raise
                connection.close()

    def save_stats(self, stats):
        self.stats = stats or {}
        self.save(update_fields=["stats", "updated"])

    def _should_enqueue_processing(self):
        if not self.file:
            return False
        if self._state.adding:
            return True

        stored_file_name = (
            type(self)
            .objects.filter(pk=self.pk)
            .values_list("file", flat=True)
            .first()
        )
        return stored_file_name != self.file.name


class BaseHarvestedData(CommonControlField):
    """
    Modelo base abstrato para armazenar dados coletados de diferentes endpoints.
    Contém campos comuns a todos os tipos de dados.
    """

    base_form_class = CoreAdminModelForm

    identifier = models.CharField(
        _("ID Externo"),
        max_length=255,
        unique=True,
        db_index=True,
        help_text=_("Identificador único do registro no sistema externo"),
    )
    source_url = models.URLField(
        _("URL da Fonte"),
        blank=True,
        null=True,
    )
    raw_data = models.JSONField(
        _("Dados Brutos"),
        default=dict,
        blank=True,
        help_text=_("Dados completos retornados pelo endpoint"),
    )
    harvest_status = models.CharField(
        _("Status da Coleta"),
        max_length=20,
        choices=HarvestStatus.choices,
        default=HarvestStatus.PENDING,
        db_index=True,
    )
    index_status = models.CharField(
        _("Status da Indexação"),
        max_length=20,
        choices=IndexStatus.choices,
        default=IndexStatus.PENDING,
        db_index=True,
    )
    datestamp = models.DateTimeField(
        verbose_name=_("Data do registro"),
        blank=True,
        null=True,
    )
    last_harvest_attempt = models.DateTimeField(
        _("Última Tentativa de Coleta"), blank=True, null=True
    )
    indexed_at = models.DateTimeField(_("Indexado em"), blank=True, null=True)
    index_name = models.CharField(
        _("Nome do Índice"),
        max_length=100,
        blank=True,
        null=True,
        help_text=_("Nome do índice no OpenSearch onde foi indexado"),
    )

    panels = [
        FieldPanel("identifier"),
        FieldPanel("source_url"),
        FieldPanel("raw_data"),
        FieldPanel("harvest_status"),
        FieldPanel("index_status"),
        FieldPanel("last_harvest_attempt"),
        FieldPanel("indexed_at"),
        FieldPanel("index_name"),
        InlinePanel("harvest_error_log"),
    ]

    class Meta:
        abstract = True
        indexes = [
            models.Index(fields=["identifier"]),
        ]

    def __str__(self):
        return f"{self.identifier}"

    def mark_as_in_progress(self):
        self.harvest_status = HarvestStatus.IN_PROGRESS
        self.updated = timezone.now()
        self.save(update_fields=["harvest_status", "updated"])

    def mark_as_success(self):
        self.harvest_status = HarvestStatus.SUCCESS
        self.last_harvest_attempt = timezone.now()
        self.updated = timezone.now()
        self.save(update_fields=["harvest_status", "last_harvest_attempt", "updated"])

    def mark_as_failed(self, error_message=None):
        self.harvest_status = HarvestStatus.FAILED
        self.last_harvest_attempt = timezone.now()
        self.updated = timezone.now()
        self.save(update_fields=["harvest_status", "last_harvest_attempt", "updated"])

    def mark_as_indexed(self, index_name):
        self.index_status = IndexStatus.SUCCESS
        self.indexed_at = timezone.now()
        self.index_name = index_name
        self.updated = timezone.now()
        self.save(
            update_fields=[
                "harvest_status",
                "index_status",
                "indexed_at",
                "index_name",
                "updated",
            ]
        )

    def mark_as_index_failed(self, error_message=None):
        self.index_status = IndexStatus.FAILED
        self.updated = timezone.now()
        self.save(update_fields=["harvest_status", "index_status", "updated"])

    def is_indexed(self):
        return bool(self.identifier) and self.index_status == IndexStatus.SUCCESS

    def set_attrs_from_article_info(self, article_info, datestamp):
        datestamp = datestamp if datestamp else None
        self.source_url = (
            article_info.get("source")[0] if article_info.get("source") else None
        )
        self.raw_data = article_info
        self.datestamp = datestamp
        self.last_harvest_attempt = datestamp
        self.save()

    def get_document_for_indexing(self):
        return self.raw_data


class HarvestedPreprint(BaseHarvestedData, ClusterableModel):
    """
    Modelo para dados de preprint.
    """

    class Meta:
        verbose_name = _("Dados de preprint puro")
        verbose_name_plural = _("Dados de preprint")


    @classmethod
    def get_latest_preprint(cls):
        # Recupera o ultimo registro de Preprint a partir do header.datestamp armazenado no campo datestamp
        try:
            return HarvestedPreprint.objects.latest("datestamp")
        except HarvestedPreprint.DoesNotExist:
            return None

    @classmethod
    def get_latest_preprint_token(cls):
        latest = (
            HarvestedPreprint.objects.exclude(last_resumption_token__isnull=True)
            .exclude(last_resumption_token="")
            .order_by("-updated")
            .first()
        )
        return latest.last_resumption_token if latest else None


class HarvestedArticle(BaseHarvestedData, ClusterableModel):
    """
    Modelo para dados de artigos SciELO coletados via ArticleMeta.
    """

    class Meta:
        verbose_name = _("Dados de artigo SciELO")
        verbose_name_plural = _("Dados de artigos SciELO")

    @classmethod
    def get_latest_article(cls):
        try:
            return cls.objects.exclude(datestamp__isnull=True).latest("datestamp")
        except cls.DoesNotExist:
            return None


class HarvestedBook(BaseHarvestedData, ClusterableModel):
    type_data = models.CharField(
        _("Tipo de data"),
        max_length=20,
        blank=True,
        null=True,
        help_text=_("Part ou Monograph"),
    )
    parent = models.ForeignKey(
        "self",
        verbose_name=_("Monograph"),
        related_name="parts",
        blank=True,
        null=True,
        on_delete=models.SET_NULL,
        help_text=_("Monograph relacionado quando o tipo for Part"),
    )
    last_seq = models.BigIntegerField(
        _("Última sequência"),
        blank=True,
        null=True,
        db_index=True,
        help_text=_("Sequência do _changes processada para este registro"),
    )

    panels = BaseHarvestedData.panels + [
        FieldPanel("type_data"),
        FieldPanel("parent"),
        FieldPanel("last_seq"),
    ]

    class Meta:
        verbose_name = _("Dados de Scielo Book")
        verbose_name_plural = _("Dados de Scielo Books")


class HarvestedSciELOData(BaseHarvestedData, ClusterableModel):
    type_data = models.CharField(
        _("Tipo de dado"),
        max_length=20,
        blank=True,
        null=True,
        help_text=_("dataset ou dataverse"),
    )

    class Meta:
        verbose_name = _("Dados de Scielo Data")
        verbose_name_plural = _("Dados de Scielo")

    @property
    def get_url_dataverse(self):
        return self.raw_data.get("theme", {}).get("linkUrl")

class BaseHarvestErrorLog(models.Model):
    field_name = models.CharField(
        _("Campo com Erro"),
        max_length=100,
        blank=True,
        null=True,
        db_index=True,
        help_text=_("Nome do campo que causou o erro, se aplicável"),
    )
    exception_type = models.TextField(_("Exception Type"), null=True, blank=True)
    exception_message = models.TextField(
        _("Mensagem de Erro"), help_text=_("Descrição detalhada do erro")
    )

    exception_traceback = models.TextField(
        _("Traceback do Erro"),
        blank=True,
        null=True,
        help_text=_("Stack trace completo do erro (para debugging)"),
    )
    is_resolved = models.BooleanField(
        _("Erro Resolvido"),
        default=False,
        db_index=True,
        help_text=_("Indica se o erro foi resolvido"),
    )
    occurrence_date = models.DateTimeField(
        _("Data de ocorrência"),
        blank=True,
        null=True,
    )
    context_data = models.JSONField(
        _("Dados de Contexto"),
        default=dict,
        blank=True,
        help_text=_("Informações adicionais sobre o contexto do erro"),
    )
    resolved_at = models.DateTimeField(
        _("Resolvido em"),
        blank=True,
        null=True,
        help_text=_("Quando o erro foi resolvido"),
    )


class HarvestErrorLogPreprint(BaseHarvestErrorLog):
    preprint = ParentalKey(
        HarvestedPreprint, related_name="harvest_error_log", on_delete=models.CASCADE
    )


class HarvestErrorLogArticle(BaseHarvestErrorLog):
    article = ParentalKey(
        HarvestedArticle, related_name="harvest_error_log", on_delete=models.CASCADE
    )


class HarvestErrorLogBook(BaseHarvestErrorLog):
    book = ParentalKey(
        HarvestedBook, related_name="harvest_error_log", on_delete=models.CASCADE
    )


class HarvestErrorLogSciELOData(BaseHarvestErrorLog):
    scielo_data = ParentalKey(
        HarvestedSciELOData, related_name="harvest_error_log", on_delete=models.CASCADE
    )

class TransformationScript(CommonControlField):
    """
    Modelo para armazenar scripts Painless de transformação de dados.
    Permite configurar via interface a transformação de dados raw para bronze.
    """

    name = models.CharField(
        _("Nome"),
        max_length=100,
        help_text=_("Nome identificador do script de transformação"),
    )
    description = models.TextField(
        _("Descrição"),
        blank=True,
        null=True,
        help_text=_("Descrição do que este script faz"),
    )
    source_index = models.CharField(
        _("Índice de Origem"),
        max_length=100,
        help_text=_("Nome do índice OpenSearch de origem (ex: raw_scielo_book)"),
    )
    dest_index = models.CharField(
        _("Índice de Destino"),
        max_length=100,
        help_text=_("Nome do índice OpenSearch de destino (ex: bronze_scielo_books)"),
    )
    query_script = models.TextField(
        _("Query JSON"),
        help_text=_(
            "Query JSON para selecionar documentos. "
            "Use {{identifier}} como placeholder para o ID do documento."
        ),
        null=True,
        blank=True
    )
    transform_script = models.TextField(
        _("Script Painless"),
        help_text=_(
            "Script Painless para transformação dos dados. "
            "Acesse os dados brutos via ctx._source.raw_data"
        ),
    )
    is_active = models.BooleanField(
        _("Ativo"),
        default=True,
        db_index=True,
        help_text=_("Se desativado, a transformação não será executada"),
    )
    harvest_model = models.CharField(
        _("Modelo de Coleta"),
        max_length=50,
        choices=HarvestModelChoice.choices,
        blank=True,
        null=True,
        db_index=True,
        help_text=_("Modelo de coleta associado a este script para transformação automática"),
    )

    panels = [
        FieldPanel("harvest_model"),
        FieldPanel("name"),
        FieldPanel("description"),
        FieldPanel("source_index"),
        FieldPanel("dest_index"),
        FieldPanel("is_active"),
        FieldPanel("query_script"),
        FieldPanel("transform_script"),
    ]

    class Meta:
        verbose_name = _("Script de Transformação")
        verbose_name_plural = _("Scripts de Transformação")

    def __str__(self):
        return f"{self.name} ({self.source_index})"

    base_form_class = CoreAdminModelForm


class OpenAlexHarvestRequest(CommonControlField, ClusterableModel):
    """
    Log de cada GET ao snapshot OpenAlex (manifest ou part gzip).
    Não armazena o payload dos works, apenas URL, IDs filtrados e metadados.
    """

    base_form_class = CoreAdminModelForm

    request_url = models.TextField(
        _("URL da requisição"),
        help_text=_("URL HTTPS efetiva do objeto no snapshot S3"),
    )
    request_kind = models.CharField(
        _("Tipo de requisição"),
        max_length=20,
        choices=OpenAlexRequestKind.choices,
        db_index=True,
    )
    updated_date = models.DateField(
        _("Data do manifest ou da partição"),
        blank=True,
        null=True,
        db_index=True,
        help_text=_("Data do manifest ou updated_date extraída da URL da partição"),
    )
    publication_year_from = models.PositiveIntegerField(
        _("Ano de publicação mínimo"),
        default=2018,
    )
    is_xpac = models.BooleanField(
        _("Filtrar is_xpac"),
        blank=True,
        null=True,
        help_text=_("Quando definido, coleta apenas works com is_xpac igual a este valor"),
        default=False
    )
    document_ids = models.JSONField(
        _("IDs dos documentos"),
        default=list,
        blank=True,
        help_text=_("IDs OpenAlex dos works com publication_year no filtro"),
    )
    result_count = models.PositiveIntegerField(
        _("Quantidade de IDs"),
        default=0,
    )
    manifest_record_count = models.PositiveIntegerField(
        _("Record count do manifest"),
        blank=True,
        null=True,
        help_text=_("files[].meta.record_count da part no manifest"),
    )
    harvest_status = models.CharField(
        _("Status da Coleta"),
        max_length=20,
        choices=HarvestStatus.choices,
        default=HarvestStatus.PENDING,
        db_index=True,
    )
    index_status = models.CharField(
        _("Status da Indexação"),
        max_length=20,
        choices=IndexStatus.choices,
        default=IndexStatus.PENDING,
        db_index=True,
    )
    requested_at = models.DateTimeField(
        _("Requisitado em"),
        blank=True,
        null=True,
        db_index=True,
    )

    panels = [
        FieldPanel("request_url"),
        FieldPanel("request_kind"),
        FieldPanel("updated_date"),
        FieldPanel("publication_year_from"),
        FieldPanel("is_xpac"),
        # FieldPanel("document_ids"),
        FieldPanel("result_count"),
        FieldPanel("manifest_record_count"),
        FieldPanel("harvest_status"),
        FieldPanel("index_status"),
        FieldPanel("requested_at"),
        InlinePanel("harvest_error_log"),
    ]

    class Meta:
        verbose_name = _("Requisição OpenAlex")
        verbose_name_plural = _("Requisições OpenAlex")
        indexes = [
            models.Index(fields=["request_kind", "harvest_status"]),
            models.Index(fields=["request_kind", "index_status"]),
        ]

    def __str__(self):
        return f"{self.request_kind} {self.request_url}"

    def mark_as_success(self):
        self.harvest_status = HarvestStatus.SUCCESS
        self.save(update_fields=["harvest_status", "updated"])

    def mark_as_failed(self):
        self.harvest_status = HarvestStatus.FAILED
        self.save(update_fields=["harvest_status", "updated"])

    def mark_as_index_in_progress(self):
        self.index_status = IndexStatus.IN_PROGRESS
        self.save(update_fields=["index_status", "updated"])

    def mark_as_indexed(self):
        self.index_status = IndexStatus.SUCCESS
        self.save(update_fields=["index_status", "updated"])

    def mark_as_index_failed(self):
        self.index_status = IndexStatus.FAILED
        self.save(update_fields=["index_status", "updated"])

    @classmethod
    def get_completed_part_urls(cls):
        return set(
            cls.objects.filter(
                request_kind=OpenAlexRequestKind.PART,
                harvest_status=HarvestStatus.SUCCESS,
            ).values_list("request_url", flat=True)
        )

    @classmethod
    def get_incomplete_part(cls, request_url):
        return (
            cls.objects.filter(
                request_kind=OpenAlexRequestKind.PART,
                request_url=request_url,
            )
            .exclude(harvest_status=HarvestStatus.SUCCESS)
            .order_by("-updated", "-pk")
            .first()
        )

    @classmethod
    def get_incomplete_manifest(cls, updated_date):
        return (
            cls.objects.filter(
                request_kind=OpenAlexRequestKind.MANIFEST,
                updated_date=updated_date,
            )
            .exclude(harvest_status=HarvestStatus.SUCCESS)
            .order_by("-updated", "-pk")
            .first()
        )


class HarvestErrorLogOpenAlex(BaseHarvestErrorLog):
    openalex_request = ParentalKey(
        OpenAlexHarvestRequest,
        related_name="harvest_error_log",
        on_delete=models.CASCADE,
    )
