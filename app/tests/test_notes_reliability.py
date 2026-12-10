from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

from pptx import Presentation

from app.core.config import Settings
from app.core.database import DatabaseManager, JobRow
from app.core.postgres_job_store import PostgresJobStore
from app.domain.models import GenerationEngine, GenerationOptions, JobRecord, JobStatus, NotesGenerationResult, PipelineResult, TokenUsage
from app.services.integrity import PptxIntegrityValidator
from app.services.jobs import JobProcessor
from app.services.notes.openai_generator import GenerationCheckpoint, OpenAINotesGenerator
from app.services.notes_writer import PptxNotesWriter
from app.services.pipeline import PresentationPipeline
from app.services.ppt_parser import PptxParser


def create_deck(path):
    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[5])
    slide.shapes.title.text = "Source slide"
    deck.save(path)


def test_export_resumes_from_complete_checkpoint_without_renderer_or_ai(tmp_path):
    source = tmp_path / "source.pptx"
    output = tmp_path / "result.pptx"
    create_deck(source)
    parser = PptxParser()
    deck = parser.parse(source)
    options = GenerationOptions(engine=GenerationEngine.openai, use_vision=True)
    generator = OpenAINotesGenerator(api_key="test", client=Mock(), use_vision=True)
    generator.generate = Mock(side_effect=AssertionError("An export retry must not call AI"))
    checkpoint = GenerationCheckpoint(
        signature=generator._checkpoint_signature(deck, deck, options, True),
        notes={"1": "Checkpoint note survives."}, usage=TokenUsage(input_tokens=10),
        request_count=1,
    )
    artifact = tmp_path / "ai-checkpoint.json"
    artifact.write_text(checkpoint.model_dump_json(), encoding="utf-8")
    factory, renderer = Mock(), Mock()
    factory.get.return_value = generator
    renderer.available.side_effect = AssertionError("An export retry must not render again")
    pipeline = PresentationPipeline(
        parser=parser, generator_factory=factory, notes_writer=PptxNotesWriter(),
        integrity_validator=PptxIntegrityValidator(parser), settings=Settings(),
        renderer=renderer,
    )

    result = pipeline.process(source, output, options, Mock())
    assert result.resumed_slide_count == result.generated_notes_count == 1
    assert result.used_vision and result.request_count == 1
    assert result.input_tokens == 10
    assert Presentation(output).slides[0].notes_slide.notes_text_frame.text == "Checkpoint note survives."
    generator.generate.assert_not_called()
    renderer.render.assert_not_called()

    assert generator.completed_checkpoint(deck, deck, options.model_copy(update={"use_vision": False}), tmp_path) is None
    artifact.write_text(checkpoint.model_copy(update={"notes": {}}).model_dump_json(), encoding="utf-8")
    assert generator.completed_checkpoint(deck, deck, options, tmp_path) is None


def test_restart_resumes_processing_job_and_retention_keeps_it(tmp_path):
    database = DatabaseManager(f"sqlite:///{(tmp_path / 'recovery.db').as_posix()}")
    database.init_schema()
    store = PostgresJobStore(tmp_path, database)
    source = tmp_path / "input.pptx"
    create_deck(source)
    deck = PptxParser().parse(source)
    job = JobRecord(
        id="adsorpsi", original_filename="input.pptx", input_path=str(source),
        options=GenerationOptions(), status=JobStatus.processing,
        credit_reservation_key="already-reserved", credit_required=1,
    )
    store.save(job)
    with database.session() as session:
        session.get(JobRow, job.id).updated_at = datetime.now(UTC) - timedelta(days=14)
        session.commit()
    assert store.cleanup_expired(24) == 0
    assert store.interrupted_job_ids() == [job.id]

    pipeline, entitlements = Mock(), Mock()
    pipeline.settings.job_internal_retries = 0

    def export(source, output, *args, **kwargs):
        output.write_bytes(Path(source).read_bytes())
        return PipelineResult(
            deck=deck, slide_count=1, target_slide_count=1, existing_notes_count=0,
            generated_notes_count=1, preserved_existing_notes_count=0,
        )

    pipeline.process.side_effect = export
    processor = JobProcessor(store, pipeline, entitlements=entitlements)
    processor.run(job.id)
    pipeline.process.assert_not_called()
    processor.run(job.id, resume_interrupted=True)
    processor.run(job.id, resume_interrupted=True)

    completed = store.get(job.id)
    assert completed.status == JobStatus.completed
    assert completed.credit_reservation_key == "already-reserved"
    assert store.interrupted_job_ids() == []
    pipeline.process.assert_called_once()
    assert entitlements.mock_calls == []


def test_libreoffice_timeout_uses_text_without_reconverting_the_entire_deck(tmp_path):
    source, output = tmp_path / "source.pptx", tmp_path / "output.pptx"
    create_deck(source)
    parser = PptxParser()
    factory = Mock()
    factory.get.return_value.generate.return_value = NotesGenerationResult(
        notes={1: "Note recovered from slide text."}, provider="openai",
    )
    renderer = Mock()
    renderer.name = "libreoffice"
    renderer.available.return_value = True
    renderer.render.side_effect = TimeoutError("fixture conversion timeout")
    pipeline = PresentationPipeline(
        parser=parser, generator_factory=factory, notes_writer=PptxNotesWriter(),
        integrity_validator=PptxIntegrityValidator(parser), renderer=renderer,
        settings=Settings(openai_use_vision=True, openai_vision_fallback_to_text=True),
    )
    result = pipeline.process(source, output, GenerationOptions(engine=GenerationEngine.openai, use_vision=True), Mock())

    renderer.render.assert_called_once()
    assert not factory.get.return_value.generate.call_args.args[1].use_vision
    assert result.generated_notes_count == 1
    assert Presentation(output).slides[0].notes_slide.notes_text_frame.text == "Note recovered from slide text."
