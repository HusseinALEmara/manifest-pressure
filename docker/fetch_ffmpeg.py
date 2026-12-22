"""Download the container's ffmpeg: goes on after a broken connection, and refuses anything but the published file."""
import hashlib
import shutil
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ADDRESS = "https://github.com/jellyfin/jellyfin-ffmpeg/releases/download/v8.1.3-2/jellyfin-ffmpeg8_8.1.3-2-trixie_{}.deb"
SHA256 = {
    "amd64": "82bd7422530740af738891c54b548eadf9bb572ff875976eddbe231e6f02482b",
    "arm64": "21e7f67d3fe70b4c757f8c5064f1317e2580a08b3b84460b7a79af0a99c1095f",
}
TRIES = 60


def fetch(url: str, part: Path) -> None:
    for _ in range(TRIES):
        have = part.stat().st_size if part.exists() else 0
        request = urllib.request.Request(url, headers={"Range": f"bytes={have}-"} if have else {})
        try:
            with urllib.request.urlopen(request, timeout=60) as answer:
                if have and answer.status != 206:  # the server sends everything again
                    have = 0
                total = have + int(answer.headers.get("Content-Length") or 0)
                with open(part, "ab" if have else "wb") as out:
                    shown = time.monotonic()
                    while chunk := answer.read(65536):
                        out.write(chunk)
                        have += len(chunk)
                        if time.monotonic() - shown > 10:
                            shown = time.monotonic()
                            print(f"ffmpeg: {have / 1e6:.1f} of {total / 1e6:.1f} MB", flush=True)
            if have >= total:
                return
        except urllib.error.HTTPError as exc:
            if exc.code == 416:  # nothing is missing
                return
            print(f"ffmpeg: {exc}; trying again", flush=True)
        except OSError as exc:
            print(f"ffmpeg: {exc}; going on from {have / 1e6:.1f} MB", flush=True)
        time.sleep(3)
    raise SystemExit("ffmpeg could not be downloaded; build again to go on from here")


def main(arch: str, cache: str, target: str) -> None:
    part = Path(cache) / f"ffmpeg_{SHA256[arch][:12]}.deb"
    fetch(ADDRESS.format(arch), part)
    if hashlib.sha256(part.read_bytes()).hexdigest() != SHA256[arch]:
        part.unlink()
        raise SystemExit("ffmpeg is not the file that was published; build again")
    shutil.copyfile(part, target)


if __name__ == "__main__":
    main(*sys.argv[1:])
