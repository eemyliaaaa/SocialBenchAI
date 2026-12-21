"""Local strategy workbench: transparent analytics and manually managed studies."""
from datetime import date, timedelta
import math
import re
import secrets
from statistics import median

from flask import abort, flash, redirect, render_template, request, session, url_for


def init_schema(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS strategy_campaigns (
            id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            title TEXT NOT NULL, start_date TEXT NOT NULL, end_date TEXT NOT NULL,
            notes TEXT NOT NULL DEFAULT '');
        CREATE TABLE IF NOT EXISTS strategy_experiments (
            id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            title TEXT NOT NULL, theme TEXT NOT NULL, action TEXT NOT NULL,
            start_date TEXT NOT NULL, end_date TEXT NOT NULL, target REAL NOT NULL,
            status TEXT NOT NULL DEFAULT 'Planned', baseline_total INTEGER NOT NULL,
            baseline_negative INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS strategy_post_formats (
            record_id INTEGER PRIMARY KEY REFERENCES social_media_data(id) ON DELETE CASCADE,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            format TEXT NOT NULL CHECK(format IN ('Video','Image','Carousel','Text','Other')));
    """)
    db.commit()


def day_of(row):
    try:
        return date.fromisoformat((row.get('published_at') or '')[:10])
    except ValueError:
        return None


def within(rows, start, end):
    return [r for r in rows if (day := day_of(r)) is not None and start <= day <= end]


def share(numerator, total):
    # Keep precision for thresholds and targets; templates round only for display.
    return 100 * numerator / total if total else None


# Experimental phrase rules: these deliberately expose unknown clauses for review.
POSITIVE = re.compile(r"\b(sedap|sedak|delicious|tasty|good|great|excellent|friendly|mesra|bersih|clean|selesa|comfortable|murah|berbaloi|best|bagus|cepat|fast|fresh|segar|puas hati|suka)\b", re.I)
NEGATIVE = re.compile(r"\b(lambat|slow|mahal|expensive|rude|kasar|dirty|kotor|bad|terrible|tawar|bland|basi|stale|kecewa|disappointed|cold|sejuk|crowded|sesak|burnt|hangus|overpriced|poor)\b", re.I)
NEGATION = re.compile(r"\b(tak|tidak|not|isn't|wasn't|kurang|x|tk|tok)\b(?:\s+\w+){0,2}\s*$", re.I)
CLAUSES = re.compile(r"[.!?;,\n]+|\b(?:but|however|although|tapi|tetapi|namun|and|dan)\b|แต่|และ", re.I)


def mixed_opinions(text, patterns, match):
    from sentiment_languages import sentiment_cues
    aspects = {}
    for clause in CLAUSES.split(text):
        clause = clause.strip()
        if not clause:
            continue
        labels = {cue['sentiment'] for cue in sentiment_cues(clause)} - {'unknown'}
        label = 'mixed' if len(labels) > 1 else next(iter(labels), 'unknown')
        for theme in match(clause, patterns):
            aspects.setdefault(theme, []).append(dict(clause=clause, sentiment=label))
    result = []
    for theme, clauses in aspects.items():
        labels = {c['sentiment'] for c in clauses} - {'unknown'}
        result.append(dict(theme=theme, clauses=clauses,
                           sentiment='mixed' if 'mixed' in labels or len(labels) > 1 else next(iter(labels), 'unknown')))
    known = {item['sentiment'] for item in result}
    return dict(aspects=result, mixed='mixed' in known or {'positive', 'negative'} <= known)


def blind_spots(rows, main, patterns, match):
    main_rows = [r for r in rows if r['business_name'] == main and r['sentiment'] in {'positive','negative','neutral'}]
    peers = [r for r in rows if r['business_name'] != main and r['sentiment'] in {'positive','negative','neutral'}]
    result = []
    for theme in patterns:
        own = [r for r in main_rows if r['sentiment'] == 'positive' and theme in match(r['text'], patterns)]
        other = [r for r in peers if r['sentiment'] == 'positive' and theme in match(r['text'], patterns)]
        a, b = share(len(own), len(main_rows)), share(len(other), len(peers))
        result.append(dict(theme=theme, own=len(own), peers=len(other), own_total=len(main_rows), peer_total=len(peers),
                           own_share=a, peer_share=b, gap=round(a-b, 1) if a is not None and b is not None else None,
                           signal=len(main_rows)>=10 and len(peers)>=10 and len(own)>=3 and a-b>=10,
                           evidence=own))
    return sorted(result, key=lambda r: (not r['signal'], -(r['gap'] if r['gap'] is not None else -101)))


def radar(rows, main, patterns, match, end):
    own = [r for r in rows if r['business_name'] == main and r['sentiment'] in {'positive','negative','neutral'}]
    recent = within(own, end-timedelta(days=6), end)
    baseline = within(own, end-timedelta(days=27), end-timedelta(days=7))
    result = []
    for theme in patterns:
        now = [r for r in recent if r['sentiment']=='negative' and theme in match(r['text'], patterns)]
        old = [r for r in baseline if r['sentiment']=='negative' and theme in match(r['text'], patterns)]
        a, b = share(len(now),len(recent)), share(len(old),len(baseline))
        eligible = len(recent)>=10 and len(baseline)>=20
        signal = eligible and len(now)>=3 and a-b>=10 and a>=2*b
        result.append(dict(theme=theme, now=len(now), old=len(old), recent_total=len(recent), baseline_total=len(baseline),
                           now_share=a, old_share=b, signal=signal, eligible=eligible, evidence=now))
    return sorted(result, key=lambda r: (not r['signal'], -r['now']))


def summary(comments, posts, main):
    own = [r for r in comments if r['business_name']==main and r['sentiment'] in {'positive','negative','neutral'}]
    peers = [r for r in comments if r['business_name']!=main and r['sentiment'] in {'positive','negative','neutral'}]
    eligible_posts = [r for r in posts if r['business_name']==main and r.get('likes') is not None and r.get('shares') is not None]
    return dict(total=len(own), negative=sum(r['sentiment']=='negative' for r in own),
                negative_share=share(sum(r['sentiment']=='negative' for r in own),len(own)),
                peer_total=len(peers), peer_share=share(sum(r['sentiment']=='negative' for r in peers),len(peers)),
                posts=len(eligible_posts), median_engagement=median([r['likes']+r['shares'] for r in eligible_posts]) if eligible_posts else None)


def campaign_result(campaign, comments, posts, main, as_of):
    start, end = date.fromisoformat(campaign['start_date']), date.fromisoformat(campaign['end_date'])
    days = (end-start).days+1
    previous = start-timedelta(days=days)
    before = summary(within(comments,previous,start-timedelta(days=1)), within(posts,previous,start-timedelta(days=1)),main)
    after = summary(within(comments,start,min(end,as_of)),within(posts,start,min(end,as_of)),main)
    delta = round(after['negative_share']-before['negative_share'],1) if after['negative_share'] is not None and before['negative_share'] is not None else None
    peer_delta = round(after['peer_share']-before['peer_share'],1) if after['peer_share'] is not None and before['peer_share'] is not None else None
    return dict(before=before, after=after, delta=delta, peer_delta=peer_delta,
                previous=previous, previous_end=start-timedelta(days=1), complete=as_of>=end)


def content_dna(posts, patterns, match):
    groups = {}
    for row in posts:
        if row.get('likes') is None or row.get('shares') is None:
            continue
        text = row.get('post_caption') or row.get('comment_text') or ''
        day = day_of(row)
        dimensions = [('Format',row['format']), ('Caption length','Short (under 80)' if len(text)<80 else 'Medium (80–200)' if len(text)<=200 else 'Long (over 200)')]
        dimensions += [('Topic',theme) for theme in match(text,patterns)] or [('Topic','Unmatched')]
        if day:
            dimensions.append(('Publication day',day.strftime('%A')))
        for dimension, value in dimensions:
            key = (row['platform'], dimension, value)
            groups.setdefault(key,[]).append(row)
    result = []
    for (platform,dimension,value), items in groups.items():
        result.append(dict(platform=platform,dimension=dimension,value=value,count=len(items),
                           median=median([r['likes']+r['shares'] for r in items]), evidence=items))
    return sorted(result,key=lambda r:(r['platform'],r['dimension'],-r['median']))


def parse_date(value):
    try:
        day = date.fromisoformat(value or '')
        if not date(1901,1,1)<=day<=date(9998,12,31):
            raise ValueError()
        return day
    except (TypeError, ValueError):
        raise ValueError('Choose a valid date between 1901 and 9998.')


def text_field(form,key,label,limit=200):
    value = form.get(key,'').strip()
    if not value or len(value)>limit:
        raise ValueError(f'{label} must contain 1–{limit} characters.')
    return value


def register_tools(app, api):
    @app.route('/strategy-tools', methods=['GET','POST'])
    @api.login_required
    def strategy_tools():
        db, uid = api.get_db(), session['user_id']
        from workspace_improvements import init_studies, snapshot_evidence
        init_studies(db)
        token = session.setdefault('strategy_tools_csrf',secrets.token_urlsafe(32))
        tool = request.args.get('tool','blind-spots')
        tools = {'blind-spots':'Blind Spot Map','mixed':'Mixed Opinions','radar':'Issue Radar','campaigns':'Campaign Explorer','content':'Content DNA','experiments':'Experiments'}
        if tool not in tools:
            abort(400)
        try:
            end = parse_date(request.args.get('end') or date.today().isoformat())
            window = int(request.args.get('window','90'))
            if window not in (28,90,365):
                raise ValueError('Choose a supported data window.')
        except ValueError as error:
            abort(400, str(error))
        start = end-timedelta(days=window-1)
        filters = dict.fromkeys(api.SENTIMENT_FILTER_FIELDS,'')
        filters.update(kind='comment')
        comments = [dict(r) for r in api._sentiment_scope_rows(db,uid,filters)]
        for row in comments:
            for pattern,replacement in api.FEEDBACK_PRIVATE_TEXT:
                row['text'] = pattern.sub(replacement,row['text'])
        conditions, params = api._publication_scope(uid,{'platform':''})
        records = api._dashboard_records(db,conditions,params)
        unique,_ = api._dashboard_unique_posts(records)
        posts = [dict(r) for r in unique.values()]
        formats = {r['record_id']:r['format'] for r in db.execute('SELECT * FROM strategy_post_formats WHERE user_id=?',(uid,))}
        original_types = {r['id']:r['post_type'] for r in db.execute('SELECT id,post_type FROM social_media_data WHERE user_id=? AND record_type=\'post\'',(uid,))}
        for row in posts:
            for field in ('post_caption','comment_text'):
                text = row.get(field) or ''
                for pattern,replacement in api.FEEDBACK_PRIVATE_TEXT:
                    text = pattern.sub(replacement,text)
                row[field] = text
            raw = (original_types.get(row['id']) or '').lower()
            row['format'] = formats.get(row['id']) or {'video':'Video','reel':'Video','image':'Image','photo':'Image','carousel':'Carousel','text':'Text'}.get(raw,'Unknown')
        patterns,match,main = api.SENTIMENT_THEME_PATTERNS,api._matching_feedback_themes,api.current_main_business()
        scoped = within(comments,start,end)
        scoped_posts = [r for r in within(posts,start,end) if r['business_name']==main]
        preview = None
        custom_text = ''

        def render_tools(status=200, form=None):
            data = {}
            if tool=='blind-spots':
                data['blind'] = blind_spots(scoped,main,patterns,match)
            elif tool=='radar':
                data['radar'] = radar(comments,main,patterns,match,end)
            elif tool=='mixed':
                page = max(1,request.args.get('page',1,type=int))
                mixed_rows = sorted(scoped,key=lambda r:(r['published_at'] or '',r['id']),reverse=True)
                pages = max(1,math.ceil(len(mixed_rows)/20))
                page = min(page,pages)
                data.update(mixed_rows=[dict(row=r,analysis=mixed_opinions(r['text'],patterns,match)) for r in mixed_rows[(page-1)*20:page*20]],page=page,pages=pages)
            elif tool=='campaigns':
                data['campaigns'] = [dict(row=dict(r),result=campaign_result(dict(r),comments,posts,main,min(end,date.today()))) for r in db.execute('SELECT * FROM strategy_campaigns WHERE user_id=? AND archived=? ORDER BY id DESC',(uid,int(request.args.get('archived')=='1')))]
            elif tool=='content':
                data['dna'] = content_dna(scoped_posts,patterns,match)
                data['posts'] = sorted(scoped_posts,key=lambda r:r['id'],reverse=True)
                data['eligible_posts'] = sum(r.get('likes') is not None and r.get('shares') is not None for r in scoped_posts)
            elif tool=='experiments':
                experiments = []
                for r in db.execute('SELECT * FROM strategy_experiments WHERE user_id=? AND archived=? ORDER BY id DESC',(uid,int(request.args.get('archived')=='1'))):
                    study = dict(r)
                    observed = within([r for r in comments if r['business_name']==main and r['sentiment'] in api.SENTIMENT_LABELS],date.fromisoformat(study['start_date']),min(end,date.today(),date.fromisoformat(study['end_date'])))
                    count = sum(r['sentiment']=='negative' and study['theme'] in match(r['text'],patterns) for r in observed)
                    rate = share(count,len(observed))
                    study.update(total=len(observed),negative=count,rate=rate,
                                 baseline_share=share(study['baseline_negative'],study['baseline_total']),
                                 complete=min(end,date.today())>=date.fromisoformat(study['end_date']),
                                 enough=len(observed)>=10 and study['baseline_total']>=10)
                    study['met'] = study['complete'] and study['enough'] and rate is not None and rate<=study['target']
                    experiments.append(study)
                data['experiments'] = experiments
            from strategy_lab import ACTIONS
            draft=dict(form or {})
            suggested=request.args.get('theme')
            if not form and suggested in ACTIONS:
                draft.update(theme=suggested,title=f'Improve {suggested.lower()}',action_text=ACTIONS[suggested])
            return render_template('dashboard.html',active_page='strategy-tools',page_title='Strategy Workbench',
                                   tool=tool,tool_names=tools,tools_data=data,tools_token=token,tools_start=start,
                                   tools_end=end,tools_window=window,tools_comments=len(scoped),tools_posts=len(scoped_posts),
                                   tools_themes=list(patterns),tools_preview=preview,tools_text=custom_text,
                                   tools_form=draft,tools_main=main,tools_draft_evidence=request.args.getlist('evidence_id')[:50]),status

        if request.method=='POST':
            if not secrets.compare_digest(token.encode(),request.form.get('csrf_token','').encode()):
                abort(400)
            action = request.form.get('action')
            try:
                if action=='mixed':
                    custom_text = text_field(request.form,'text','Comment',2000)
                    for pattern,replacement in api.FEEDBACK_PRIVATE_TEXT:
                        custom_text = pattern.sub(replacement,custom_text)
                    preview = mixed_opinions(custom_text,patterns,match)
                elif action in {'campaign','experiment'}:
                    title = text_field(request.form,'title','Title')
                    a,b = parse_date(request.form.get('start')),parse_date(request.form.get('finish'))
                    if not 1<=(b-a).days+1<=90:
                        raise ValueError('Choose an end date on or after the start, within 90 days.')
                    if action=='campaign':
                        notes = request.form.get('notes','').strip()
                        if len(notes)>2000:
                            raise ValueError('Notes must be at most 2000 characters.')
                        db.execute('INSERT INTO strategy_campaigns(user_id,title,start_date,end_date,notes) VALUES (?,?,?,?,?)',(uid,title,a.isoformat(),b.isoformat(),notes))
                    else:
                        theme = request.form.get('theme')
                        if theme not in patterns:
                            raise ValueError('Choose a recognised feedback theme.')
                        action_text = text_field(request.form,'action_text','Planned action',2000)
                        try:
                            target = float(request.form.get('target',''))
                        except ValueError:
                            raise ValueError('Target must be a percentage between 0 and 100.')
                        if not math.isfinite(target) or not 0<=target<=100:
                            raise ValueError('Target must be a percentage between 0 and 100.')
                        baseline = within([r for r in comments if r['business_name']==main and r['sentiment'] in api.SENTIMENT_LABELS],a-timedelta(days=(b-a).days+1),a-timedelta(days=1))
                        count = sum(r['sentiment']=='negative' and theme in match(r['text'],patterns) for r in baseline)
                        db.execute('''INSERT INTO strategy_experiments(user_id,title,theme,action,start_date,end_date,target,baseline_total,baseline_negative)
                                      VALUES (?,?,?,?,?,?,?,?,?)''',(uid,title,theme,action_text,a.isoformat(),b.isoformat(),target,len(baseline),count))
                    if action=='experiment':
                        study_id=db.execute('SELECT last_insert_rowid()').fetchone()[0]
                        evidence=snapshot_evidence(db,uid,request.form.getlist('evidence_id'))
                        db.execute('UPDATE strategy_experiments SET baseline_start=?,baseline_end=?,baseline_theme=?,evidence_json=? WHERE id=? AND user_id=?',
                            ((a-timedelta(days=(b-a).days+1)).isoformat(),(a-timedelta(days=1)).isoformat(),theme,__import__('json').dumps(evidence),study_id,uid))
                    db.commit()
                    flash('Campaign saved.' if action=='campaign' else 'Experiment saved with a baseline snapshot.','success')
                elif action=='format':
                    record_id = request.form.get('record_id',type=int)
                    fmt = request.form.get('format')
                    if fmt not in {'Video','Image','Carousel','Text','Other'}:
                        raise ValueError('Choose a supported post format.')
                    if not db.execute('SELECT 1 FROM social_media_data WHERE id=? AND user_id=? AND record_type=\'post\'',(record_id,uid)).fetchone():
                        abort(404)
                    db.execute('''INSERT INTO strategy_post_formats(record_id,user_id,format) VALUES (?,?,?)
                                  ON CONFLICT(record_id) DO UPDATE SET format=excluded.format WHERE user_id=excluded.user_id''',(record_id,uid,fmt))
                    db.commit()
                    flash('Post format saved.','success')
                elif action=='experiment-status':
                    status = request.form.get('status')
                    if status not in {'Planned','Running','Completed'}:
                        raise ValueError('Choose a valid experiment status.')
                    previous=db.execute('SELECT * FROM strategy_experiments WHERE id=? AND user_id=? AND archived=0',(request.form.get('id',type=int),uid)).fetchone()
                    if not previous: abort(404)
                    changed = db.execute('UPDATE strategy_experiments SET status=?,version=version+1 WHERE id=? AND user_id=? AND version=?',(status,previous['id'],uid,previous['version']))
                    if changed.rowcount!=1:
                        abort(404)
                    import json
                    from workspace_improvements import now
                    db.execute('INSERT INTO strategy_study_history(user_id,kind,study_id,before_json,after_json,changed_at) VALUES (?,?,?,?,?,?)',
                        (uid,'experiment',previous['id'],json.dumps(dict(previous)),json.dumps({**dict(previous),'status':status,'version':previous['version']+1}),now()))
                    db.commit()
                    flash('Experiment status updated.','success')
                else:
                    abort(400)
                if action!='mixed':
                    return redirect(url_for('strategy_tools',tool=tool,end=end.isoformat(),window=window))
            except ValueError as error:
                db.rollback()
                flash(str(error),'error')
                # Preserve the entered study for correction instead of silently losing it.
                return render_tools(422, request.form)
        return render_tools()

