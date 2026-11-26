from codepilot.evaluation import run_evaluation


def test_offline_evaluation_runs_all_fixed_tasks():
    report = run_evaluation()

    assert len(report.results) == 9
    assert report.success_rate == 1.0
    assert all(result.success for result in report.results)
    assert all(run.status == "completed" for run in report.runs)
    assert all(run.tool_errors == 0 for run in report.runs)


def test_offline_evaluation_covers_a_two_round_fix():
    report = run_evaluation()

    steps = {run.task_id: run.steps for run in report.runs}
    assert steps["codepilot-006"] == 7
    assert all(count == 5 for task_id, count in steps.items() if task_id != "codepilot-006")


def test_live_evaluation_reports_success_tokens_and_cost(monkeypatch):
    from agentops import load_tasks
    from codepilot import cli
    from codepilot.evaluation import DEFAULT_TASKS_PATH, build_offline_model, run_live_evaluation

    task = next(t for t in load_tasks(DEFAULT_TASKS_PATH) if t.task_id == "codepilot-003")
    seen = []

    def fake_build_model(settings, repo, offline, profile=None):
        seen.append(profile)
        model = build_offline_model(task, repo)
        complete = model.complete

        def counting(request):
            response = complete(request)
            return type(response)(
                content=response.content,
                tool_calls=response.tool_calls,
                input_tokens=1_000,
                output_tokens=100,
            )

        model.complete = counting
        return model

    monkeypatch.setattr(cli, "build_model", fake_build_model)

    report = run_live_evaluation(
        profile="fast",
        task_ids=["codepilot-003"],
        input_cost_per_million=1.0,
        output_cost_per_million=2.0,
    )

    assert seen == ["fast"]
    assert report["tasks"] == 1 and report["success_rate"] == 1.0
    row = report["results"][0]
    assert row["model_calls"] == 5 and row["input_tokens"] == 5_000 and row["output_tokens"] == 500
    assert report["total_cost_usd"] == round(5_000 / 1e6 + 500 * 2 / 1e6, 6)
    assert report["model_profile"] == "fast"


def test_live_evaluation_records_provider_failures_instead_of_crashing(monkeypatch):
    from codepilot import cli
    from codepilot.evaluation import run_live_evaluation

    def broken(settings, repo, offline, profile=None):
        raise ValueError("model profile ghost needs GHOST_KEY to be set")

    monkeypatch.setattr(cli, "build_model", broken)
    report = run_live_evaluation(profile="ghost", task_ids=["codepilot-001"])

    assert report["success_rate"] == 0.0
    assert "GHOST_KEY" in report["results"][0]["error"]
