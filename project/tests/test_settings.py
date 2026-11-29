import os
import runpy
import tempfile
import unittest
from argparse import ArgumentParser
from pathlib import Path
from unittest.mock import patch

from project.settings import Settings, resolve_cli_model


class SharedSettingsTests(unittest.TestCase):
    def test_both_apps_load_the_same_model_and_key(self):
        repository = Path(__file__).resolve().parents[2]
        standalone_source = (
            repository / "project" / "Single Agent" / "Single Agent" / "single_agent" / "app" / "config" / "settings.py"
        )
        with patch.dict(os.environ, {}, clear=True):
            standalone_class = runpy.run_path(str(standalone_source))["Settings"]
            self.assertEqual(Settings.model_config["env_file"], repository / ".env")
            self.assertEqual(standalone_class.model_config["env_file"], repository / ".env")
            with tempfile.TemporaryDirectory() as directory:
                env_file = Path(directory) / ".env"
                env_file.write_text("OPENAI_MODEL=file-model\nOPENAI_API_KEY=local-test-value\n", encoding="utf-8-sig")
                shared = Settings(_env_file=env_file)
                standalone = standalone_class(_env_file=env_file)
                self.assertEqual(shared.openai_model, "file-model")
                self.assertEqual(shared.openai_model, standalone.openai_model)
                self.assertIsNotNone(shared.openai_api_key)
                self.assertEqual(shared.openai_api_key, standalone.openai_api_key)
                with patch.dict(os.environ, {"OPENAI_MODEL": "shell-model"}):
                    self.assertEqual(Settings(_env_file=env_file).openai_model, "shell-model")
                    self.assertEqual(standalone_class(_env_file=env_file).openai_model, "shell-model")

    def test_cli_uses_configured_model_and_honors_explicit_modes(self):
        with patch.dict(os.environ, {"PHANTOM_MODEL": "configured-model", "OPENAI_API_KEY": "local-test-value"}, clear=True):
            settings = Settings(_env_file=None)
        parser = ArgumentParser()
        self.assertEqual(resolve_cli_model(parser, settings, offline=False, model=None), "configured-model")
        self.assertEqual(resolve_cli_model(parser, settings, offline=False, model="override"), "override")
        self.assertIsNone(resolve_cli_model(parser, settings, offline=True, model=None))

    def test_google_configuration_selects_only_the_gemini_model_and_key(self):
        values = {
            "LLM_PROVIDER": "google",
            "GOOGLE_MODEL": "gemini-3.8-flash",
            "GEMINI_API_KEY": "local-gemini-test-value",
            "OPENAI_MODEL": "other-model",
            "OPENAI_API_KEY": "local-openai-test-value",
        }
        with patch.dict(os.environ, values, clear=True):
            settings = Settings(_env_file=None)
        self.assertEqual(resolve_cli_model(ArgumentParser(), settings, offline=False, model=None), "gemini-3.8-flash")
        self.assertEqual(settings.require_api_key(), settings.google_api_key)
        self.assertNotEqual(settings.require_api_key(), settings.openai_api_key)
