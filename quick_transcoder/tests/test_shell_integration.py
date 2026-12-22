import sys
import uuid
from pathlib import Path

import pytest

QT_ROOT = Path(__file__).resolve().parent.parent
if str(QT_ROOT) not in sys.path:
    sys.path.insert(0, str(QT_ROOT))

if sys.platform != "win32":
    pytest.skip("Windows Registry tests require win32", allow_module_level=True)

import winreg

from app.config import VIDEO_EXTS
from app.shell_integration import (
    MENU_ENTRIES,
    SENDTO_SHORTCUT_NAME,
    START_MENU_SHORTCUT_NAME,
    VERB_KEY_NAME,
    _delete_reg_tree,
    get_shell_status,
    install_context_menu,
    uninstall_context_menu,
)


def test_cascading_registry_install_and_clean_uninstall(tmp_path: Path):
    test_prefix = f"Software\\QuickTranscodeTest_{uuid.uuid4().hex}"
    sendto_dir = tmp_path / "SendTo"
    start_menu_dir = tmp_path / "StartMenu"

    try:
        status = install_context_menu(
            include_sendto=True,
            include_start_menu=True,
            raise_explorer_limit=False,
            base_reg_prefix=test_prefix,
            sendto_dir=sendto_dir,
            start_menu_dir=start_menu_dir,
        )
        assert status["installed"] is True
        assert status["registered_extensions"] == len(VIDEO_EXTS)
        assert status["directory_registered"] is True
        assert status["sendto_installed"] is True
        assert status["start_menu_installed"] is True
        assert (sendto_dir / SENDTO_SHORTCUT_NAME).is_file()
        assert (start_menu_dir / START_MENU_SHORTCUT_NAME).is_file()

        # Verify cascading verb structure and Player MultiSelectModel on parent AND every subcommand
        for sub_base in (
            f"{test_prefix}\\SystemFileAssociations\\.mp4\\shell\\{VERB_KEY_NAME}",
            f"{test_prefix}\\Directory\\shell\\{VERB_KEY_NAME}",
        ):
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, sub_base, 0, winreg.KEY_READ) as k:
                mui, _ = winreg.QueryValueEx(k, "MUIVerb")
                subcmds, _ = winreg.QueryValueEx(k, "SubCommands")
                multiselect, _ = winreg.QueryValueEx(k, "MultiSelectModel")
                assert mui == "Quick Transcode"
                assert subcmds == ""
                assert multiselect == "Player"

            for sub_id, label, preset, autostart in MENU_ENTRIES:
                sub_key = f"{sub_base}\\shell\\{sub_id}"
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, sub_key, 0, winreg.KEY_READ) as sk:
                    sub_multi, _ = winreg.QueryValueEx(sk, "MultiSelectModel")
                    assert sub_multi == "Player"

                cmd_key = f"{sub_key}\\command"
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, cmd_key, 0, winreg.KEY_READ) as ck:
                    cmd_val, _ = winreg.QueryValueEx(ck, "")
                    assert 'launcher.py" ' in cmd_val
                    assert cmd_val.endswith('"%1"')
                    if preset:
                        assert f"--preset {preset}" in cmd_val
                    if autostart:
                        assert "--autostart" in cmd_val

        # Uninstall cleanly
        removed_res = uninstall_context_menu(
            base_reg_prefix=test_prefix,
            sendto_dir=sendto_dir,
            start_menu_dir=start_menu_dir,
        )
        assert removed_res["installed"] is False
        assert removed_res["registered_extensions"] == 0
        assert removed_res["directory_registered"] is False
        assert removed_res["sendto_installed"] is False
        assert removed_res["start_menu_installed"] is False
        assert removed_res["removed_keys"] == len(VIDEO_EXTS) + 1
        assert not (sendto_dir / SENDTO_SHORTCUT_NAME).exists()
        assert not (start_menu_dir / START_MENU_SHORTCUT_NAME).exists()

        after = get_shell_status(
            base_reg_prefix=test_prefix,
            sendto_dir=sendto_dir,
            start_menu_dir=start_menu_dir,
        )
        assert after["installed"] is False
        assert after["start_menu_installed"] is False
    finally:
        _delete_reg_tree(winreg.HKEY_CURRENT_USER, test_prefix)
