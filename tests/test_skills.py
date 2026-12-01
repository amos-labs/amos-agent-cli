from pathlib import Path
import tempfile
import unittest

from harness import assigned_skills, configure_agent
from session import Session
from skill_catalog import SkillCatalog


class SkillsTest(unittest.TestCase):
    def test_search_load_and_confine_package_resources(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            package = root / "print-quotes"
            package.mkdir()
            (package / "SKILL.md").write_text(
                "---\nname: print-quotes\ndescription: >\n  Typeset estimates and proposals.\n---\nUse the template."
            )
            (root / "broken").mkdir()
            (root / "broken/SKILL.md").write_text("missing metadata")
            (root / "outside").write_text("external text")
            (package / "outside-link").symlink_to(root / "outside")
            catalog = SkillCatalog([root])
            self.assertEqual(catalog.matches("an estimate"), ["print-quotes"])
            self.assertEqual(catalog.matches("a greeting"), [])
            self.assertEqual(len(catalog.errors), 1)
            self.assertIn("Use the template.", catalog.skill_read("print-quotes"))
            for resource in ("../outside", "outside-link"):
                with self.assertRaises(ValueError):
                    catalog.skill_read("print-quotes", resource)

    def test_named_agents_persist_independent_assignments(self):
        config = {"agents": {"coding": {"skills": ["quote-pdf"]}}}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "session.json"
            session = Session(path)
            session.custom_agents["estimator"] = {"base": "coding", "instructions": "Prepare estimates."}
            session.mode = "estimator"
            configure_agent(session, "skills remove quote-pdf", config)
            self.assertEqual(assigned_skills(config, Session(path), "estimator"), [])
            self.assertEqual(assigned_skills(config, session, "coding"), ["quote-pdf"])
            with self.assertRaises(ValueError):
                configure_agent(session, "skills add quote-pdf missing-skill", config)
            self.assertEqual(assigned_skills(config, session, "estimator"), [])
            configure_agent(session, "skills add quote-pdf", config)
            self.assertEqual(assigned_skills(config, Session(path), "estimator"), ["quote-pdf"])
            configure_agent(session, "skills default", config)
            self.assertNotIn("skills", Session(path).agent_settings["estimator"])
