"""Evidence-based strategy tools using workspace-owned comments only."""
from collections import Counter
from datetime import date, timedelta
import secrets

from flask import abort, flash, redirect, render_template, request, session, url_for


ACTIONS = {
    "Food quality": "Review the most mentioned dishes and run a preparation quality check.",
    "Service quality": "Review service feedback with the team and agree on one service improvement.",
    "Price and value": "Review menu value and explain portions, bundles and prices clearly.",
    "Dining experience": "Inspect the dining environment against the specific concerns raised.",
    "Product satisfaction": "Review unmet expectations and follow up on recurring product concerns.",
    "Delivery or waiting time": "Review peak-hour queues and test an order handoff improvement.",
}


def analyze(rows, main_business, patterns, match, end):
    """Compare equal publication windows; retain evidence for every theme."""
    start = end - timedelta(days=6)
    previous = start - timedelta(days=7)
    groups = {theme: {"main": [], "peers": []} for theme in patterns}
    current, before = [], []
    for row in rows:
        try:
            day = date.fromisoformat((row["published_at"] or "")[:10])
        except ValueError:
            continue
        if not previous <= day <= end:
            continue
        if row["business_name"] == main_business:
            (current if day >= start else before).append(row)
        if day >= start and row["sentiment"] == "negative":
            for theme in match(row["text"], patterns):
                groups[theme]["main" if row["business_name"] == main_business else "peers"].append(row)

    def share(items):
        return 100 * sum(r["sentiment"] == "negative" for r in items) / len(items) if items else None

    opportunities, tasks = [], []
    for theme, evidence in groups.items():
        if len(evidence["peers"]) >= 3:
            opportunities.append({"theme": theme, "evidence": evidence["peers"],
                                  "businesses": len({r["business_name"] for r in evidence["peers"]}),
                                  "action": ACTIONS[theme]})
        if evidence["main"]:
            tasks.append({"theme": theme, "evidence": evidence["main"], "action": ACTIONS[theme],
                          "priority": "High" if len(evidence["main"]) >= 5 else "Review"})
    opportunities.sort(key=lambda item: (-len(item["evidence"]), item["theme"]))
    tasks.sort(key=lambda item: (-len(item["evidence"]), item["theme"]))
    drivers = []
    for theme in patterns:
        now = [r for r in current if r["sentiment"] == "negative" and theme in match(r["text"], patterns)]
        old = [r for r in before if r["sentiment"] == "negative" and theme in match(r["text"], patterns)]
        if now or old:
            drivers.append({"theme": theme, "now": len(now), "before": len(old),
                            "delta": len(now) - len(old), "evidence": now})
    drivers.sort(key=lambda item: (-abs(item["delta"]), item["theme"]))
    a, b = share(current), share(before)
    return dict(opportunities=opportunities, tasks=tasks, drivers=drivers,
                current=current, before=before, current_share=a, previous_share=b,
                change=a-b if a is not None and b is not None else None,
                start=start, end=end, previous=previous, previous_end=start-timedelta(days=1),
                platforms=Counter(r["platform"] for r in current if r["sentiment"] == "negative"))


def register_strategy(app, api):
    @app.route("/strategy-lab", methods=["GET", "POST"])
    @api.login_required
    def strategy_lab():
        db = api.get_db()
        db.execute("""CREATE TABLE IF NOT EXISTS strategy_tasks (
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            theme TEXT NOT NULL, status TEXT NOT NULL, completed_at TEXT,
            PRIMARY KEY(user_id, theme))""")
        db.commit()
        token = session.setdefault("strategy_csrf", secrets.token_urlsafe(32))
        if request.method == "POST":
            if not secrets.compare_digest(token.encode(), request.form.get("csrf_token", "").encode()):
                abort(400)
            theme, status = request.form.get("theme"), request.form.get("status")
            if theme not in ACTIONS or status not in {"Suggested", "Planned", "Completed"}:
                abort(400)
            db.execute("""INSERT INTO strategy_tasks(user_id, theme, status, completed_at)
                VALUES (?, ?, ?, ?) ON CONFLICT(user_id, theme) DO UPDATE SET
                status=excluded.status, completed_at=excluded.completed_at""",
                (session["user_id"], theme, status, date.today().isoformat() if status == "Completed" else None))
            db.commit()
            flash(f"{theme} saved as {status.lower()}.", "success")
            return redirect(url_for("strategy_lab", end=request.form.get("end", ""), _anchor="action-board"))
        try:
            end = date.fromisoformat(request.args.get("end") or date.today().isoformat())
            if end < date(1900, 1, 15):
                raise ValueError("Date outside supported range")
        except ValueError:
            abort(400, "Choose a valid week ending date.")
        filters = dict.fromkeys(api.SENTIMENT_FILTER_FIELDS, "")
        filters.update(kind="comment", start=(end-timedelta(days=13)).isoformat(), end=end.isoformat(), status="analysed")
        rows = [dict(r) for r in api._sentiment_scope_rows(db, session["user_id"], filters)]
        for row in rows:
            for pattern, replacement in api.FEEDBACK_PRIVATE_TEXT:
                row["text"] = pattern.sub(replacement, row["text"])
        result = analyze(rows, api.current_main_business(), api.SENTIMENT_THEME_PATTERNS, api._matching_feedback_themes, end)
        states = {r["theme"]: dict(r) for r in db.execute("SELECT * FROM strategy_tasks WHERE user_id=?", (session["user_id"],))}
        # Keep saved work visible even when the selected week has no matching feedback.
        existing = {task["theme"] for task in result["tasks"]}
        for theme in states:
            if theme not in existing and theme in ACTIONS:
                result["tasks"].append(dict(theme=theme, action=ACTIONS[theme], evidence=[], priority="Saved"))
        for task in result['tasks']:
            state=states.get(task['theme'],{})
            if state.get('action_text'):
                task['action']=state['action_text']
            import json
            task['saved_evidence']=[]
            for item in json.loads(state.get('evidence_json') or '[]'):
                text=item.get('comment_text') or ''
                for pattern,replacement in api.FEEDBACK_PRIVATE_TEXT:
                    text=pattern.sub(replacement,text)
                task['saved_evidence'].append({**item,'text':text})
        return render_template("dashboard.html", active_page="strategy", page_title="Strategy Lab",
                               lab=result, task_states=states, strategy_token=token, main_business=api.current_main_business(),
                               previous_week=(end-timedelta(days=7)).isoformat() if end >= date(1900, 1, 22) else None,
                               next_week=(end+timedelta(days=7)).isoformat() if end <= date(9999, 12, 24) else None)
