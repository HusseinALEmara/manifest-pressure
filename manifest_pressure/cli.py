"""Global CLI entry points for Manifest Pressure."""
from __future__ import annotations

from manifest_pressure import audio, bootstrap, image, player, scenes, video


def startmf_main() -> None:
    bootstrap.main()


def mfpc_main() -> None:
    video.main()


def mfpc_gui_main() -> None:
    """The same tool in a desktop window; the terminal command stays as it is."""
    from manifest_pressure import gui
    gui.main()


def mfpp_main() -> None:
    image.main()


def mfpv_main() -> None:
    audio.main()


def manifestplayer_main() -> None:
    player.main()


def mfpcut_main() -> None:
    scenes.main()
