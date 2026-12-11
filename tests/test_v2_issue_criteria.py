"""Read formatted criteria without editing the authenticated GitLab task."""
import pytest

from opencode_pipeline.gitlab_client import extract_acceptance_criteria
from opencode_pipeline.v2_acceptance_resume import identity
from opencode_pipeline.v2_issue_criteria import criteria


@pytest.mark.parametrize('heading', ["## Critères d'acceptation", "## **Critères d'acceptation**",
                                    '## **Critères d’acceptation**', '## **Acceptance criteria**',
                                    '## Acceptance criteria'])
def test_v2_criteria_markdown_heading(heading):
    body = '## Description\nDescription\n\n' + heading + '\n- [ ] A\n- [x] B\n  suite\n1. C\n\n## Prompt\nP'
    assert criteria(body) == ['A', 'B suite', 'C']


def test_original_issue_binding_preserved_and_v1_unchanged():
    body = "## Description\nD\n## Prompt\nP\n## **Critères d'acceptation**\n- A\n- B"
    issue = {'project':'team/tasks','iid':158,'author':'trusted','title':'Feature','description':body}
    def bind(row):
        return identity('https://gitlab.example','team/code','main',row,'a'*40,'node',('src/app.js',),())
    original = bind(issue)
    assert criteria(issue['description']) == ['A', 'B']
    assert bind(issue) == original and issue['description'] == body
    assert extract_acceptance_criteria(body) == []  # V1 not changed
    assert bind(issue | {'description': body.replace('**','')}) != original


@pytest.mark.parametrize('body', ["## Prompt\nNo criteria", "## **Critères d'acceptation**\n",
                                 "## **Critères d'acceptation*\n- A"])
def test_no_invented_criteria(body):
    assert criteria(body) == []
