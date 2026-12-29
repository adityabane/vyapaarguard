import sys
import types

from vyapaar_guard import extraction


def test_voice_transcription_uses_gemini_audio_and_returns_transcript(monkeypatch):
    received = {}

    class Part:
        @staticmethod
        def from_bytes(data, mime_type):
            received["audio"] = (data, mime_type)
            return "audio-part"

    class Client:
        def __init__(self, api_key):
            received["key"] = api_key
            self.models = types.SimpleNamespace(generate_content=self.generate)

        def generate(self, **kwargs):
            received["contents"] = kwargs["contents"]
            return types.SimpleNamespace(text="बजट कितना बाकी है?")

        def close(self):
            pass

    fake_genai = types.ModuleType("google.genai")
    fake_genai.Client = Client
    fake_types = types.ModuleType("google.genai.types")
    fake_types.Part = Part
    fake_types.GenerateContentConfig = lambda **kwargs: kwargs
    fake_google = types.ModuleType("google")
    fake_google.genai = fake_genai
    monkeypatch.setitem(sys.modules, "google", fake_google)
    monkeypatch.setitem(sys.modules, "google.genai", fake_genai)
    monkeypatch.setitem(sys.modules, "google.genai.types", fake_types)
    monkeypatch.setenv("GEMINI_API_KEY", "server-key")
    monkeypatch.setenv("GEMINI_MODEL", "test-model")
    result = extraction.transcribe_audio(b"recorded audio", "audio/webm")
    assert result == "बजट कितना बाकी है?"
    assert received["audio"] == (b"recorded audio", "audio/webm")
    assert received["key"] == "server-key"


def test_voice_transcription_reports_missing_key(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("GEMINI_MODEL", "test-model")
    try:
        extraction.transcribe_audio(b"audio")
    except RuntimeError as exc:
        assert "GEMINI_API_KEY" in str(exc)
    else:
        raise AssertionError("missing Gemini key should be reported")
