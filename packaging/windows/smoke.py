"""从已解压的 Windows 发行包测试启动、浏览器、导入、原页与备份。"""

import argparse
import hashlib
import os
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

import httpx


def check_scan(client: httpx.Client, materials: str) -> None:
    from io import BytesIO

    from PIL import Image, ImageDraw, ImageFont

    raster = Image.new("RGB", (760, 160), "white")
    ImageDraw.Draw(raster).text(
        (32, 36), "SAMPLE ROCK 27", font=ImageFont.load_default(size=64), fill="black"
    )
    source = BytesIO()
    raster.save(source, format="PDF", resolution=72)
    m = (
        client.post(
            materials, files={"file": ("synthetic-scan.pdf", source.getvalue(), "application/pdf")}
        )
        .raise_for_status()
        .json()
    )
    base = f"{materials}/{m['id']}/versions/{m['version']}"
    assert client.get(base + "/original").raise_for_status().content == source.getvalue()
    blocks = client.get(base + "/units/1").raise_for_status().json()["blocks"]
    assert all(b["evidence_use"] != "eligible" for b in blocks)
    result = client.post(base + "/pages/1/ocr").raise_for_status().json()
    assert "ROCK" in result["text"].upper()
    print("合成扫描原件、实际 OCR 识字和证据隔离通过。")


def check_reopened(client, project_id, material, original):
    base = f"/api/projects/{project_id}"
    assert client.get(base).raise_for_status().json()["project"]["id"] == project_id
    found = client.get(base + "/materials").raise_for_status().json()
    assert any(m["id"] == material["id"] and m["version"] == material["version"] for m in found)
    assert (
        client.get(base + f"/materials/{material['id']}/versions/{material['version']}/original")
        .raise_for_status()
        .content
        == original
    )


@contextmanager
def running(package, python, work, data, env):
    log = work / (data.name + ".log")
    with log.open("wb") as output:
        process = subprocess.Popen(
            [
                str(python),
                "-X",
                "utf8",
                str(package / "start.py"),
                "--no-browser",
                "--port",
                "0",
                "--data-dir",
                str(data),
            ],
            env=env,
            stdout=output,
            stderr=subprocess.STDOUT,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    try:
        url = ""
        for _ in range(300):
            if process.poll() is not None:
                raise RuntimeError(log.read_text(encoding="utf-8", errors="replace"))
            for line in log.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.startswith("StudyRoute 地址 "):
                    url = line.split()[-1]
            if url:
                try:
                    if httpx.get(url + "api/status", timeout=1, trust_env=False).is_success:
                        break
                except httpx.TransportError:
                    pass
            time.sleep(0.1)
        else:
            raise RuntimeError("打包版服务未就绪")
        yield url

    finally:
        process.terminate()
        process.wait(timeout=10)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("package", type=Path, help="包含 start.py 和 runtime 的解压目录")
    parser.add_argument("--browser", type=Path, help="可选 Chromium 系浏览器的可执行文件")
    parser.add_argument(
        "--audio", action="store_true", help="用已安装的两种中文语音合成并解码一段对话"
    )
    parser.add_argument(
        "--play-stop",
        action="store_true",
        help="在专用 Windows 音频设备播放、停止并重播，需操作者另验听感",
    )
    parser.add_argument("--ocr", action="store_true", help="用本机 OCR 识别无文字层的合成扫描页")
    args = parser.parse_args()
    package = args.package.resolve()
    python = package / "runtime" / "python.exe"
    assert python.samefile(sys.executable), "请用该发行包的 runtime/python.exe 执行此测试"
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        data = work / "study"
        env = {k: v for k, v in os.environ.items() if not k.startswith("STUDYROUTE_")}
        with running(package, python, work, data, env) as url:
            with httpx.Client(base_url=url, trust_env=False, timeout=20) as client:
                page = client.get("/")
                assert page.is_success and 'id="root"' in page.text
                created = client.post(
                    "api/projects", json={"title": "便携包验收", "goal": "解释速度变化"}
                )
                created.raise_for_status()
                project_id = created.json()["id"]
                base = f"api/projects/{project_id}"
                objective = client.get(base).raise_for_status().json()["objective"]["id"]
                path = (
                    client.post(
                        base + "/paths",
                        json={
                            "name": "本机时区",
                            "strategy": "teach_first",
                            "modules": [
                                {
                                    "name": "起步",
                                    "objectives": [{"objective_id": objective, "kind": "concept"}],
                                }
                            ],
                        },
                    )
                    .raise_for_status()
                    .json()
                )
                queue = (
                    client.get(base + "/paths/" + path["id"] + "/queue").raise_for_status().json()
                )
                assert (
                    queue["timezone"] == "Asia/Shanghai"
                    and queue["next"]["objective_id"] == objective
                )
                materials = f"api/projects/{project_id}/materials"
                if args.ocr:
                    check_scan(client, materials)
                sample = next((package / "samples").glob("*.pdf"))
                content = sample.read_bytes()
                added = client.post(
                    materials, files={"file": (sample.name, content, "application/pdf")}
                )
                added.raise_for_status()
                m = added.json()
                preview = client.get(f"{materials}/{m['id']}/versions/{m['version']}/pdf")
                assert preview.content == content
                assert m["version"] == hashlib.sha256(content).hexdigest()
            if args.browser:
                browser = subprocess.run(
                    [
                        str(args.browser),
                        "--headless",
                        "--disable-gpu",
                        "--no-first-run",
                        "--disable-extensions",
                        "--disable-background-networking",
                        "--virtual-time-budget=3000",
                        "--dump-dom",
                        f"--user-data-dir={work / 'browser-profile'}",
                        url,
                    ],
                    capture_output=True,
                    timeout=45,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
                dom = browser.stdout.decode("utf-8", errors="replace")
                assert browser.returncode == 0 and "便携包验收" in dom, (
                    "浏览器未渲染刚建立的学习项目"
                )
        archive = work / "study.zip"
        restored = work / "restored"
        for argv in [
            ["export", "--data-dir", str(data), "--output", str(archive)],
            ["restore", "--input", str(archive), "--data-dir", str(restored)],
        ]:
            subprocess.run([str(python), "-X", "utf8", "-m", "study_route.backup", *argv], check=True)
        assert (
            restored / "materials" / m["id"] / m["version"] / "original.pdf"
        ).read_bytes() == content
        for saved in (data, restored):
            with (
                running(package, python, work, saved, env) as url,
                httpx.Client(base_url=url, trust_env=False, timeout=20) as client,
            ):
                check_reopened(client, project_id, m, content)
        print("Windows 本机干净启动、同库重开、独立恢复库重开及原件字节通过。")
        if args.browser:
            print("Windows 浏览器已渲染真实学习项目。")
        if args.audio or args.play_stop:
            from study_route.activities.media import synthesize, validate_wav

            phrase = "先找到原始记录，再比较结果。"
            clips = [
                validate_wav(synthesize([{"speaker": speaker, "text": phrase}]))[1]
                for speaker in ("host", "tutor")
            ]
            assert all(clips) and clips[0] != clips[1], "相同文本未产生两份可区分的 PCM"
            speech = synthesize(
                [
                    {"speaker": "host", "text": "怎样核对两个观测条件？"},
                    {"speaker": "tutor", "text": "先找到原始记录，再比较条件和结果。"},
                ]
            )
            rate, pcm = validate_wav(speech)
            seconds = len(pcm) / (rate * 2)
            assert seconds > 1
            print(
                f"本机双音色合成完成，已解码 {seconds:.1f} 秒，WAV SHA-256 {hashlib.sha256(speech).hexdigest()}。"
            )

            if args.play_stop:
                import winsound

                sample = work / "dialogue.wav"
                sample.write_bytes(speech)
                winsound.PlaySound(str(sample), winsound.SND_FILENAME | winsound.SND_ASYNC)
                time.sleep(min(seconds / 2, 1))
                winsound.PlaySound(None, 0)
                winsound.PlaySound(str(sample), winsound.SND_FILENAME)
                print("本机播放、停止和重播调用已完成。双音色听辨由现场操作者记录。")


if __name__ == "__main__":
    main()
