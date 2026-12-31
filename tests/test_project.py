import unittest
from unittest.mock import patch
from goldbach_cli import project


class ProjectCommands(unittest.TestCase):
    @patch.object(project, "Client")
    def test_public(self, client):
        client.return_value.request.return_value = {"project": "sample"}
        project.main(["show", "sample"])
        client.assert_called_once_with(project.SITE)

    @patch.object(project, "Client")
    @patch.object(project, "load_latest_cached_contributor_pass", return_value="test")
    @patch.object(project, "authenticated_login", return_value="Alice")
    def test_identity(self, login, cached, client):
        client.return_value.request.return_value = {"project": "sample"}
        project.main(["claim", "sample", "T000001"])
        cached.assert_called_once_with(handle="Alice", site=project.SITE)
        self.assertEqual(client.return_value.request.call_args.kwargs["json_body"], {"task":"T000001"})
        self.assertEqual(client.return_value.request.call_args.args, ("POST", "/api/v1/projects/sample/claim"))
        project.main(["submit", "sample", "123"])
        self.assertEqual(client.return_value.request.call_args.kwargs["json_body"], {"pr":123})
        self.assertEqual(client.return_value.request.call_args.args, ("POST", "/api/v1/projects/sample/submit"))

    def test_no_role_override_or_path(self):
        for args in [["join", "../other"], ["join", "sample", "reviewer"], ["claim", "sample"],
                     ["submit", "sample", "-1"], ["submit", "sample", "42/merge"]]:
            with self.assertRaises(SystemExit):
                project.main(args)
