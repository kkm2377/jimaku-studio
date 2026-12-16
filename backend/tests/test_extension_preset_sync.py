from __future__ import annotations

import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[2]


class ExtensionPresetSyncTests(unittest.TestCase):
    def test_extension_keeps_tombstones_and_syncs_through_drive(self) -> None:
        popup_js = (PROJECT_ROOT / "extension" / "popup.js").read_text(encoding="utf-8")
        gdrive_js = (PROJECT_ROOT / "extension" / "gdrive.js").read_text(encoding="utf-8")
        popup_html = (PROJECT_ROOT / "extension" / "popup.html").read_text(encoding="utf-8")

        self.assertIn('const _PRESET_RECORDS_KEY = "hintPresetSyncRecords"', popup_js)
        self.assertIn("deletedAt: now", popup_js)
        self.assertIn("/api/gdrive/presets/sync", popup_js)
        self.assertIn('findFileInFolder(folderId, "metadata.json")', gdrive_js)
        self.assertIn("findParentFolderId(fileId)", gdrive_js)
        self.assertIn("/api/gdrive/resolve-folder", popup_js)
        self.assertIn("shared_folder_id", popup_js)
        self.assertIn("drive.google.com/drive/folders/${folderId}", popup_js)
        self.assertIn('id="presetSyncStatus"', popup_html)

    def test_selected_preset_stays_selected_and_save_becomes_edit(self) -> None:
        popup_js = (PROJECT_ROOT / "extension" / "popup.js").read_text(encoding="utf-8")

        self.assertIn('btnSavePreset.textContent = "수정"', popup_js)
        self.assertIn("option.value = preset.id", popup_js)
        self.assertIn("const selectedId = presetSelect?.value", popup_js)
        self.assertNotIn('if (presetSelect) presetSelect.value = ""', popup_js)

    def test_recording_uses_only_explicit_preset_and_restores_saved_ones(self) -> None:
        popup_js = (PROJECT_ROOT / "extension" / "popup.js").read_text(encoding="utf-8")
        background_js = (PROJECT_ROOT / "extension" / "background.js").read_text(
            encoding="utf-8"
        )

        self.assertNotIn("_applyAutomaticRecordingPreset", popup_js)
        self.assertIn('if (!selectedId) {\n        textarea.value = ""', popup_js)
        self.assertIn("_loadPresetRecordsFromBackend()", popup_js)
        self.assertIn(
            'fetchWithTimeout(`${apiBase.replace(/\\/$/, "")}/api/subtitles/presets`)', popup_js
        )
        self.assertIn("_isLegacyAutomaticTitlePreset(record)", popup_js)
        self.assertIn('type: "RESOLVE_RECORDING_TITLE"', popup_js)
        self.assertIn('case "RESOLVE_RECORDING_TITLE"', background_js)

        context_index = popup_js.index('const contextHint = document.getElementById("contextHint")')
        start_index = popup_js.index('type: "START_RECORDING"', context_index)
        self.assertLess(context_index, start_index)

    def test_video_file_presets_are_also_selected_explicitly(self) -> None:
        dashboard = (PROJECT_ROOT / "backend" / "app" / "templates" / "video_dashboard.html").read_text(encoding="utf-8")

        self.assertNotIn("autoMatchPresetForFile", dashboard)
        self.assertIn("isLegacyAutomaticTitlePreset(preset)", dashboard)
        self.assertIn("프리셋 없음 (힌트 없이 만들기)", dashboard)
        self.assertIn("if (!selectedName) {\n                    contextInput.value = '';", dashboard)


if __name__ == "__main__":
    unittest.main()
