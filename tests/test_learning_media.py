import io
import shutil
import sys
import wave

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from test_quiz_workflow import TEXT, setup_quiz

from study_route.app import create_app


class MediaAuthor:
    def compose(self, *, name, instructions, context, schema):
        ref = {"passage_id": context["passages"][0]["id"], "quote": TEXT}
        if name == "teaching_diagram":
            return {
                "title": "Index lookup",
                "nodes": [
                    {"text": "Label", "sources": [ref]},
                    {"text": "Address", "sources": [ref]},
                ],
                "edges": [[0, 1]],
            }
        if name == "audio_overview":
            return {
                "title": "Index lookup",
                "lines": [
                    {"speaker": "host", "text": "What does an index do?", "sources": [ref]},
                    {"speaker": "tutor", "text": TEXT, "sources": [ref]},
                ],
            }
        raise AssertionError(name)


def test_render_and_open_a_source_linked_teaching_diagram(tmp_path):
    with TestClient(create_app(tmp_path, MediaAuthor()), base_url="http://localhost") as c:
        url, req = setup_quiz(c)
        body = {
            "activity": "diagram",
            "request_id": "fig",
            "prompt": "index",
            "material_ids": req["material_ids"],
        }
        r = c.post(url + "/activities", json=body)
        assert r.status_code == 201, r.text
        job = url + "/activities/" + r.json()["id"]
        run = c.post(job + "/advance").raise_for_status().json()
        assert run["state"] == "completed", run
        assert run["output"]["nodes"][1]["sources"][0]["quote"] == TEXT
        response = c.get(job + "/file")
        assert response.headers["content-type"] == "image/png"
        with Image.open(io.BytesIO(response.content)) as img:
            img.load()
            assert img.width >= 640 and img.getextrema()[0][0] < 100
        assert c.get(url).json()["turns"] == []


def test_audio_generation_failure_retains_transcript_and_can_resume(tmp_path):
    from study_route.activities.media import VoiceUnavailable

    calls = []

    def missing(lines):
        calls.append(lines)
        raise VoiceUnavailable("本机语音不可用")

    with TestClient(
        create_app(tmp_path, MediaAuthor(), voice_renderer=missing), base_url="http://localhost"
    ) as c:
        url, req = setup_quiz(c)
        r = c.post(
            url + "/activities",
            json={
                "activity": "audio",
                "request_id": "a",
                "prompt": "index",
                "material_ids": req["material_ids"],
            },
        ).json()
        job = url + "/activities/" + r["id"]
        draft = c.post(job + "/advance").json()
        assert draft["state"] == "queued" and len(draft["output"]["lines"]) == 2
        failed = c.post(job + "/advance").json()
        assert failed["state"] == "failed" and "语音" in failed["error"]
        assert failed["output"] == draft["output"] and c.get(job + "/file").status_code == 404
        c.post(job + "/advance").raise_for_status()
        assert len(calls) == 2


@pytest.mark.skipif(
    sys.platform != "win32" and not (shutil.which("espeak-ng") or shutil.which("espeak")),
    reason="需要本机语音引擎",
)
def test_two_voices_produce_playable_wav(tmp_path):
    with TestClient(create_app(tmp_path, MediaAuthor()), base_url="http://localhost") as c:
        url, req = setup_quiz(c)
        job = c.post(
            url + "/activities",
            json={
                "activity": "audio",
                "request_id": "a",
                "prompt": "index",
                "material_ids": req["material_ids"],
            },
        ).json()
        endpoint = url + "/activities/" + job["id"]
        c.post(endpoint + "/advance").raise_for_status()
        assert c.post(endpoint + "/advance").json()["state"] == "completed"
        with wave.open(io.BytesIO(c.get(endpoint + "/file").content)) as wav:
            assert wav.getnframes() / wav.getframerate() > 1.0
            assert len(set(wav.readframes(wav.getnframes()))) > 32


def test_pcm_join_preserves_both_clips_and_rejects_a_rate_change():
    from study_route.activities.media import VoiceUnavailable, join_clips

    def samples(rate):
        data = io.BytesIO()
        with wave.open(data, "wb") as out:
            out.setparams((1, 2, rate, 0, "NONE", ""))
            out.writeframes(bytes(range(256)) * 32)
        return data.getvalue()

    raw = join_clips([samples(16000), samples(16000)])
    with wave.open(io.BytesIO(raw)) as out:
        assert out.getframerate() == 16000
        assert out.getnframes() > 4096
        played = out.readframes(out.getnframes())
        assert played.count(bytes(range(256)) * 32) == 2
    with pytest.raises(VoiceUnavailable, match="采样率"):
        join_clips([samples(16000), samples(22050)])
