"""在已构建 web/dist 的开发机上生成 Windows x64 便携 ZIP。"""

import argparse
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.request import urlopen
from zipfile import ZIP_DEFLATED, ZipFile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
RUNTIME = "python-3.13.17-embed-amd64.zip"
RUNTIME_URL = f"https://www.python.org/ftp/python/3.13.17/{RUNTIME}"
RUNTIME_SHA256 = "9e35319bffedab8b36ad44d8f377cb4f1733bcec257a0b6d04d94f01486ddb38"
TARGET = [
    "--platform",
    "win_amd64",
    "--python-version",
    "3.13",
    "--implementation",
    "cp",
    "--abi",
    "cp313",
]


def prepare_runtime(cache: Path, runtime: Path, offline: bool = False) -> None:
    download = cache / RUNTIME
    if not download.exists():
        if offline:
            raise ValueError("离线缓存缺少嵌入式运行时")
        with urlopen(RUNTIME_URL, timeout=90) as response, download.open("xb") as target:
            shutil.copyfileobj(response, target)
    with download.open("rb") as content:
        if hashlib.file_digest(content, "sha256").hexdigest() != RUNTIME_SHA256:
            raise ValueError(f"请移除损坏的运行时缓存后重试：{download}")
    with ZipFile(download) as archive:
        archive.extractall(runtime)
    (runtime / "python313._pth").write_text(
        "python313.zip\n.\nLib/site-packages\n../app\n", encoding="ascii"
    )


def install_packages(cache: Path, runtime: Path, offline: bool = False) -> None:
    wheels = cache / "wheels"
    wheels.mkdir(exist_ok=True)
    pip = [sys.executable, "-m", "pip"]
    lock = str(HERE / "requirements-win.lock")
    # jieba 的公开发行物为纯 Python 源包；构建得到的通用 wheel 可跨平台安装。
    if not list(wheels.glob("jieba-0.42.1-*.whl")):
        if offline:
            raise ValueError("离线缓存缺少 jieba wheel")
        subprocess.run(
            pip + ["wheel", "--no-deps", "--wheel-dir", str(wheels), "jieba==0.42.1"], check=True
        )
    locked = [
        line for line in Path(lock).read_text().splitlines() if line and not line.startswith("#")
    ]
    existing = {
        p.name.split("-")[0].lower().replace("_", "-") + "==" + p.name.split("-")[1]
        for p in wheels.glob("*.whl")
    }
    if not set(locked) <= existing:
        if offline:
            raise ValueError("离线缓存缺少 Windows 依赖")
        subprocess.run(
            pip
            + [
                "download",
                *TARGET,
                "--only-binary=:all:",
                "--no-deps",
                "--find-links",
                str(wheels),
                "--dest",
                str(wheels),
                "-r",
                lock,
            ],
            check=True,
        )
    subprocess.run(
        pip
        + [
            "install",
            *TARGET,
            "--target",
            str(runtime / "Lib" / "site-packages"),
            "--no-deps",
            "--no-compile",
            "--no-index",
            "--find-links",
            str(wheels),
            "-r",
            lock,
        ],
        check=True,
    )


def check_offline_cache(cache: Path) -> None:
    missing = []
    if not (cache / RUNTIME).is_file():
        missing.append(RUNTIME)
    wheels = {
        p.name.split("-")[0].lower().replace("_", "-") + "==" + p.name.split("-")[1]
        for p in (cache / "wheels").glob("*.whl")
    }
    locked = {
        s.strip()
        for s in (HERE / "requirements-win.lock").read_text().splitlines()
        if s.strip() and not s.startswith("#")
    }
    if missing or locked - wheels:
        raise ValueError("离线缓存不完整：" + ", ".join(missing + sorted(locked - wheels)))


def build(output: Path, cache: Path, offline: bool = False) -> None:
    if offline:
        check_offline_cache(cache)
    if not (ROOT / "web/dist/index.html").is_file():
        raise ValueError("请先在 web/ 安装依赖并构建前端")
    if not (ROOT / "src/study_route/app.py").is_file():
        raise ValueError("缺少 StudyRoute API 入口")
    if output.exists():
        raise ValueError("请指定新的 ZIP 文件名")
    cache.mkdir(parents=True, exist_ok=True)
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        stage = Path(tmp) / "StudyRoute"
        runtime = stage / "runtime"
        prepare_runtime(cache, runtime, offline)
        install_packages(cache, runtime, offline)
        shutil.copytree(
            ROOT / "src/study_route",
            stage / "app/study_route",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
        shutil.copytree(ROOT / "web/dist", stage / "web/dist")
        for name in ("LICENSE", "NOTICE"):
            shutil.copyfile(ROOT / name, stage / name)
        licenses = stage / "third-party-notices"
        shutil.copytree(HERE / "licenses", licenses)
        for dependency in ("react", "react-dom", "scheduler", "vite"):
            package_dir = ROOT / "web/node_modules" / dependency
            notice = next(package_dir.glob("LICENSE*"))
            shutil.copyfile(notice, licenses / f"{dependency}.txt")
        samples = ROOT / "examples/materials"
        if samples.is_dir():
            (stage / "samples").mkdir()
            for pdf in samples.glob("*.pdf"):
                shutil.copyfile(pdf, stage / "samples" / pdf.name)
        for name in [
            "Start-StudyRoute.cmd",
            "Start-with-model.cmd",
            "start.py",
            "Readme.txt",
            "smoke.py",
            "Backup-StudyRoute.cmd",
        ]:
            shutil.copyfile(HERE / name, stage / name)
        archive_path = Path(tmp) / "release.zip"
        with ZipFile(archive_path, "w", ZIP_DEFLATED, compresslevel=6) as archive:
            for path in sorted(stage.rglob("*")):
                if path.is_file():
                    archive.write(path, path.relative_to(stage.parent))
        os.link(archive_path, output)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument(
        "--cache", type=Path, default=Path.home() / ".cache" / "study-route-win-x64"
    )
    parser.add_argument("--offline", action="store_true", help="仅使用已缓存的运行时与锁定依赖")
    args = parser.parse_args()
    build(args.output.resolve(), args.cache.resolve(), args.offline)


if __name__ == "__main__":
    main()
