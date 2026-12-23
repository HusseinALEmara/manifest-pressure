"""Global CLI entry points for Manifest Pressure."""
from __future__ import annotations

from manifest_pressure import audio, bootstrap, image, player, scenes, video


def startmf_main() -> None:
    bootstrap.main()


def mfpc_main() -> None:
    video.main()


def mfpc_gui_main() -> None:
    """The modern window; the older Tk window if the page is not built. The terminal stays as it is."""
    from manifest_pressure import webui
    webui.main()


def mfpp_main() -> None:
    image.main()


def mfpv_main() -> None:
    audio.main()


def manifestplayer_main() -> None:
    player.main()


def mfpcut_main() -> None:
    scenes.main()
