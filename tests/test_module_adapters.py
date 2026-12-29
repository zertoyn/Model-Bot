from __future__ import annotations

import base64
import json
import zipfile

import httpx
import pytest

from app.artifacts import ArtifactStore
from app.models import JobStep
from app.modules import openai_compat
from app.modules.adapters import chunk_document_text, extract_document_text
from app.modules.config import validate_module_config


def test_document_extraction_handles_text_html_and_docx(tmp_path):
    text_file = tmp_path / "notes.txt"
    text_file.write_text("A readable note.", encoding="utf-8")
    assert extract_document_text(text_file) == "A readable note."

    html_file = tmp_path / "page.html"
    html_file.write_text(
        "<html><script>ignore secret</script><body><h1>Heading</h1><p>Visible text.</p></body></html>",
        encoding="utf-8",
    )
    html_text = extract_document_text(html_file)
    assert "Visible text." in html_text
    assert "ignore secret" not in html_text

    docx_file = tmp_path / "document.docx"
    document_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        '<w:body><w:p><w:r><w:t>First paragraph</w:t></w:r></w:p>'
        '<w:p><w:r><w:t>Second paragraph</w:t></w:r></w:p></w:body></w:document>'
    )
    with zipfile.ZipFile(docx_file, "w") as archive:
        archive.writestr("word/document.xml", document_xml)
    assert extract_document_text(docx_file) == "First paragraph\nSecond paragraph"


def test_document_extraction_enforces_size_and_chunks_text(tmp_path):
    text_file = tmp_path / "long.txt"
    text_file.write_text(("paragraph " * 100) + "\n" + ("second " * 100), encoding="utf-8")

    with pytest.raises(RuntimeError, match="file-size limit"):
        extract_document_text(text_file, max_bytes=100)

    extracted = extract_document_text(text_file, max_chars=10000)
    chunks = chunk_document_text(extracted, chunk_chars=256)
    assert len(chunks) > 1
    assert all(0 < len(chunk) <= 256 for chunk in chunks)
    assert "paragraph" in " ".join(chunks)


def test_module_config_normalizes_backend_aliases_and_validates_file_policy():
    config = validate_module_config(
        "media_docs",
        {
            "backend": "llama_cpp",
            "base_url": "http://127.0.0.1:9912/v1",
            "model": "vision-gguf",
            "timeout": 45,
            "retries": 2,
            "max_file_size": 1024 * 1024,
            "chunk_overlap_chars": 64,
            "processing_mode": "auto",
            "allowed_extensions": [".png", ".pdf"],
        },
    )
    assert config["provider"] == "llama_cpp"
    assert config["model_name"] == "vision-gguf"
    assert config["timeout_sec"] == 45.0
    assert config["max_retries"] == 2
    assert config["max_file_bytes"] == 1024 * 1024
    assert config["allowed_extensions"] == [".pdf", ".png"]
    assert "backend" not in config and "model" not in config

    with pytest.raises(ValueError, match="chunk_overlap_chars"):
        validate_module_config("media_docs", {"chunk_chars": 256, "chunk_overlap_chars": 256})
    with pytest.raises(ValueError, match="unsupported extensions"):
        validate_module_config("media_docs", {"allowed_extensions": [".exe"]})


def test_stable_diffusion_module_config_validates_dimensions_and_generation_settings():
    config = validate_module_config(
        "image_gen",
        {
            "provider": "stable_diffusion_webui",
            "timeout_sec": 600,
            "width": 1024,
            "height": 768,
            "steps": 30,
            "cfg_scale": 7.5,
            "negative_prompt": "blurry",
            "sampler_name": "Euler a",
        },
    )

    assert config["timeout_sec"] == 600.0
    assert config["width"] == 1024
    assert config["height"] == 768
    assert config["cfg_scale"] == 7.5
    with pytest.raises(ValueError, match="divisible by 8"):
        validate_module_config("image_gen", {"width": 1025})


def test_document_chunker_honors_overlap_and_strategy():
    text = "a" * 280 + " " + "b" * 280
    chunks = chunk_document_text(text, chunk_chars=300, overlap_chars=40, strategy="fixed")
    assert len(chunks) == 2
    assert chunks[0][-19:] in chunks[1]
    assert len(chunks[1]) > len(text) - 300


def test_document_extraction_rejects_unknown_empty_and_binary_files(tmp_path):
    unknown = tmp_path / "payload.exe"
    unknown.write_bytes(b"binary")
    empty = tmp_path / "empty.txt"
    empty.write_bytes(b"")
    binary = tmp_path / "binary.txt"
    binary.write_bytes(b"\x00\x01")

    with pytest.raises(RuntimeError, match="Unsupported document type"):
        extract_document_text(unknown)
    with pytest.raises(RuntimeError, match="empty"):
        extract_document_text(empty)
    with pytest.raises(RuntimeError, match="binary"):
        extract_document_text(binary)


@pytest.mark.asyncio
async def test_openai_compatible_media_docs_sends_image_to_vision_model(tmp_path, monkeypatch):
    store = ArtifactStore(tmp_path / "artifacts", ttl_sec=600)
    png_data = b"\x89PNG\r\n\x1a\nimage-data"
    artifact_id = store.put("images", png_data, ".png")
    observed = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        observed["url"] = str(request.url)
        observed["payload"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"message": {"content": "The image shows a red bicycle."}}
                ]
            },
        )

    transport = httpx.MockTransport(handler)
    async_client = httpx.AsyncClient
    monkeypatch.setattr(
        openai_compat.httpx,
        "AsyncClient",
        lambda **kwargs: async_client(transport=transport, **kwargs),
    )

    result = await openai_compat.run_openai_compatible_module(
        "media_docs",
        "http://vision.example.test/v1",
        "",
        {"model_name": "local-vision", "timeout_sec": 30},
        JobStep(
            module="media_docs",
            input_artifact_ids=[artifact_id],
            params={"prompt": "What is in this image?", "mime_type": "image/png"},
        ),
        {},
        store,
    )

    assert observed["url"] == "http://vision.example.test/v1/chat/completions"
    assert observed["payload"]["model"] == "local-vision"
    image_part = observed["payload"]["messages"][1]["content"][1]
    assert image_part["image_url"]["url"] == (
        "data:image/png;base64," + base64.b64encode(png_data).decode("ascii")
    )
    assert "red bicycle" in result["text"]


@pytest.mark.asyncio
async def test_stable_diffusion_webui_sends_prompt_and_returns_png_artifact(tmp_path, monkeypatch):
    store = ArtifactStore(tmp_path / "artifacts", ttl_sec=600)
    observed = {}
    image = b"\x89PNG\r\n\x1a\nforge-image"

    async def handler(request: httpx.Request) -> httpx.Response:
        observed["url"] = str(request.url)
        observed["payload"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={"images": [base64.b64encode(image).decode("ascii")]},
        )

    transport = httpx.MockTransport(handler)
    async_client = httpx.AsyncClient
    monkeypatch.setattr(
        openai_compat.httpx,
        "AsyncClient",
        lambda **kwargs: async_client(transport=transport, **kwargs),
    )

    result = await openai_compat.run_openai_compatible_module(
        "image_gen",
        "http://forge.example.test:7860/v1",
        "",
        {
            "provider": "stable_diffusion_webui",
            "timeout_sec": 600,
            "width": 1024,
            "height": 768,
            "steps": 30,
            "cfg_scale": 7.5,
            "negative_prompt": "blurry",
            "sampler_name": "Euler a",
        },
        JobStep(module="image_gen"),
        {"text": "a cat in space"},
        store,
    )

    assert observed["url"] == "http://forge.example.test:7860/sdapi/v1/txt2img"
    assert observed["payload"]["prompt"] == "a cat in space"
    assert observed["payload"]["width"] == 1024
    assert observed["payload"]["height"] == 768
    assert observed["payload"]["negative_prompt"] == "blurry"
    assert base64.b64decode(result["artifact_base64"]) == image
    assert result["artifact_category"] == "images"
    assert result["artifact_suffix"] == ".png"


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://user:password@forge.example.test:7860",
        "http://forge.example.test:7860?token=private",
    ],
)
def test_stable_diffusion_url_rejects_credentials_and_query(endpoint):
    with pytest.raises(RuntimeError, match="without credentials or query"):
        openai_compat._stable_diffusion_api_url(endpoint)


@pytest.mark.asyncio
async def test_openai_compatible_module_retries_transient_server_errors(tmp_path, monkeypatch):
    store = ArtifactStore(tmp_path / "artifacts", ttl_sec=600)
    artifact_id = store.put("images", b"\x89PNG\r\n\x1a\nimage-data", ".png")
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(503, json={"error": "temporary"})
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "Recovered response."}}]},
        )

    transport = httpx.MockTransport(handler)
    async_client = httpx.AsyncClient
    monkeypatch.setattr(
        openai_compat.httpx,
        "AsyncClient",
        lambda **kwargs: async_client(transport=transport, **kwargs),
    )

    result = await openai_compat.run_openai_compatible_module(
        "media_docs",
        "http://vision.example.test/v1",
        "",
        {"model_name": "vision", "max_retries": 1},
        JobStep(
            module="media_docs",
            input_artifact_ids=[artifact_id],
            params={"prompt": "Describe it", "mime_type": "image/png"},
        ),
        {},
        store,
    )

    assert calls == 2
    assert result["text"].endswith("Recovered response.")
