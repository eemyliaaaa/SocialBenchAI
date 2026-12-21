"""Review, coverage, onboarding, and auditable strategy study management."""
import csv
import io
import json
import re
import secrets
from collections import Counter
from datetime import date, datetime, timedelta, timezone

from flask import abort, flash, g, redirect, render_template, request, Response, session, url_for


EXCLUDED_SQL = "NOT EXISTS (SELECT 1 FROM quality_decisions qd WHERE qd.record_id=sm.id AND qd.user_id=sm.user_id AND qd.excluded=1)"
PROCESSOR_TEXT = re.compile(r"this post shows no comments|post was read|charged as (?:one|a) post|comments above are every public one|rest are (?:replies|private)|no public comments (?:available|found)", re.I)
QUEUE_FILTERS = {'needs-review':'Needs review','pending':'Pending labels','uncertain':'Uncertain wording / score',
                 'mixed':'Mixed opinions','language':'Thai / dialect / other scripts','imported':'Imported / saved labels'}


def matches_review_state(row,state):
    if state=='all':return True
    if state=='needs-review':return bool(row['queue_tags'])
    if state in QUEUE_FILTERS:return state in row['queue_tags']
    return bool({'flagged':row['flags'],'excluded':row['excluded'],'reviewed':row['review_current'],
                 'unreviewed':not row['review_current']}.get(state))


def now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def invalidate_source_review(db,user_id,record_id):
    """Keep the audit trail, but require fresh approval after a text/type change."""
    previous=db.execute('SELECT * FROM sentiment_reviews WHERE record_id=? AND user_id=? AND active=1',(record_id,user_id)).fetchone()
    if previous is None:
        return
    db.execute('UPDATE sentiment_reviews SET active=0,approved=0 WHERE record_id=? AND user_id=?',(record_id,user_id))
    db.execute('''INSERT INTO workspace_review_history(user_id,record_id,kind,before_json,after_json,changed_at)
        VALUES (?,?,?,?,?,?)''',(user_id,record_id,'source-changed',json.dumps(dict(previous)),
        json.dumps(dict(active=0,approved=0,reason='Source text or record type changed; review again.')),now()))


def init_schema(db):
    db.executescript('''
        CREATE TABLE IF NOT EXISTS workspace_identity (
            user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
            main_business TEXT NOT NULL DEFAULT '');
        CREATE TABLE IF NOT EXISTS workspace_competitors (
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            name TEXT NOT NULL COLLATE NOCASE, PRIMARY KEY(user_id,name));
        CREATE TABLE IF NOT EXISTS sentiment_language_notes (
            record_id INTEGER PRIMARY KEY REFERENCES social_media_data(id) ON DELETE CASCADE,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            source_text TEXT NOT NULL, source_kind TEXT NOT NULL,
            method TEXT NOT NULL, language TEXT NOT NULL, mixed INTEGER NOT NULL DEFAULT 0,
            needs_review INTEGER NOT NULL DEFAULT 0, reasons_json TEXT NOT NULL DEFAULT '[]',
            version TEXT NOT NULL, updated_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS import_record_links (
            run_id INTEGER NOT NULL REFERENCES collection_runs(id) ON DELETE CASCADE,
            record_id INTEGER NOT NULL REFERENCES social_media_data(id) ON DELETE CASCADE,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            PRIMARY KEY(run_id,record_id));
        CREATE TABLE IF NOT EXISTS quality_decisions (
            record_id INTEGER PRIMARY KEY REFERENCES social_media_data(id) ON DELETE CASCADE,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            excluded INTEGER NOT NULL DEFAULT 0 CHECK(excluded IN (0,1)),
            note TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS sentiment_reviews (
            record_id INTEGER PRIMARY KEY REFERENCES social_media_data(id) ON DELETE CASCADE,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            reviewed_text TEXT NOT NULL, original_label TEXT, label TEXT NOT NULL,
            approved INTEGER NOT NULL DEFAULT 0, active INTEGER NOT NULL DEFAULT 1,
            note TEXT NOT NULL DEFAULT '', reviewed_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS workspace_review_history (
            id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            record_id INTEGER NOT NULL REFERENCES social_media_data(id) ON DELETE CASCADE,
            kind TEXT NOT NULL, before_json TEXT NOT NULL, after_json TEXT NOT NULL, changed_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS workspace_onboarding (
            user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
            dismissed INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS strategy_tasks (
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            theme TEXT NOT NULL, status TEXT NOT NULL, completed_at TEXT, PRIMARY KEY(user_id,theme));
        CREATE TABLE IF NOT EXISTS strategy_study_history (
            id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            kind TEXT NOT NULL, study_id INTEGER NOT NULL, before_json TEXT NOT NULL,
            after_json TEXT NOT NULL, changed_at TEXT NOT NULL);
    ''')
    add_columns(db,'strategy_tasks',{'action_text':"TEXT NOT NULL DEFAULT ''",'evidence_json':"TEXT NOT NULL DEFAULT '[]'",'source':"TEXT NOT NULL DEFAULT ''"})
    add_columns(db,'sentiment_reviews',{'language_or_dialect':"TEXT NOT NULL DEFAULT ''"})
    add_columns(db,'collection_runs',{'dataset_group':"TEXT NOT NULL DEFAULT ''"})


def add_columns(db,table,columns):
    existing={r['name'] for r in db.execute(f'PRAGMA table_info({table})')}
    if not existing:
        return
    for name,declaration in columns.items():
        if name not in existing:
            db.execute(f'ALTER TABLE {table} ADD COLUMN {name} {declaration}')


def init_studies(db):
    from strategy_tools import init_schema as init_tools
    init_tools(db)
    for table in ('strategy_campaigns','strategy_experiments'):
        add_columns(db,table,{'archived':'INTEGER NOT NULL DEFAULT 0','version':'INTEGER NOT NULL DEFAULT 1','evidence_json':"TEXT NOT NULL DEFAULT '[]'"})
    add_columns(db,'strategy_experiments',{'notes':"TEXT NOT NULL DEFAULT ''",'baseline_start':"TEXT NOT NULL DEFAULT ''",'baseline_end':"TEXT NOT NULL DEFAULT ''",'baseline_theme':"TEXT NOT NULL DEFAULT ''"})
    for r in db.execute("SELECT * FROM strategy_experiments WHERE baseline_start=''").fetchall():
        a,b=date.fromisoformat(r['start_date']),date.fromisoformat(r['end_date'])
        db.execute('UPDATE strategy_experiments SET baseline_start=?,baseline_end=?,baseline_theme=? WHERE id=?',((a-timedelta(days=(b-a).days+1)).isoformat(),(a-timedelta(days=1)).isoformat(),r['theme'],r['id']))
    db.commit()


def rows_for_review(db,uid):
    return [dict(r) for r in db.execute('''SELECT sm.*, COALESCE(NULLIF(TRIM(sm.business_name),''),sm.competitor_name) AS business,
        sa.sentiment, ml.sentiment AS model_label, ml.confidence AS model_confidence,
        COALESCE(q.excluded,0) AS excluded, q.note AS quality_note,
        r.label AS reviewed_label,r.approved,r.active,r.reviewed_text,r.note AS review_note,r.reviewed_at,r.language_or_dialect,
        ln.language AS language_hint,ln.method AS analysis_method,ln.needs_review AS language_review,
        ln.reasons_json AS language_reasons,ln.mixed AS mixed_opinion
        FROM social_media_data sm LEFT JOIN sentiment_analysis sa ON sa.social_media_data_id=sm.id
        LEFT JOIN sentiment_predictions ml ON ml.social_media_data_id=sm.id AND ml.user_id=sm.user_id AND ml.model_name='existing_ml'
        LEFT JOIN quality_decisions q ON q.record_id=sm.id AND q.user_id=sm.user_id
        LEFT JOIN sentiment_reviews r ON r.record_id=sm.id AND r.user_id=sm.user_id
        LEFT JOIN sentiment_language_notes ln ON ln.record_id=sm.id AND ln.user_id=sm.user_id
            AND ln.source_kind=sm.record_type AND ln.source_text=CASE WHEN sm.record_type='post'
                THEN COALESCE(NULLIF(TRIM(sm.post_caption),''),sm.comment_text) ELSE sm.comment_text END
        WHERE sm.user_id=? ORDER BY sm.id DESC''',(uid,))]


def valid_day(value):
    try:
        return date.fromisoformat((value or '')[:10])
    except ValueError:
        return None


def quality_flags(rows):
    def key(r):
        text=r.get('comment_text') if r['record_type']=='comment' else r.get('post_caption')
        return (r['platform'],r['business'],r['record_type'],' '.join((text or '').casefold().split()))
    counts=Counter(key(r) for r in rows if key(r)[-1])
    results=[]
    for r in rows:
        r=dict(r)
        text=(r.get('comment_text') if r['record_type']=='comment' else r.get('post_caption')) or ''
        flags=[]
        if PROCESSOR_TEXT.search(text): flags.append('Possible collection message')
        if not text.strip(): flags.append('Missing text')
        if not valid_day(r.get('published_at')): flags.append('Missing or invalid publication date')
        elif valid_day(r['published_at'])>date.today(): flags.append('Future publication date')
        if counts[key(r)]>1 and text.strip(): flags.append('Possible duplicate text')
        if r['record_type']=='post' and (r.get('likes') is None or r.get('shares') is None): flags.append('Incomplete engagement metrics')
        r['flags']=flags
        r['review_current']=bool(r.get('active') and r.get('reviewed_text')==(r.get('comment_text') or ''))
        if r.get('language_review') and not r['review_current']:
            flags.append('Language or sentiment needs review')
        r['language_reasons']=json.loads(r.get('language_reasons') or '[]')
        from sentiment_languages import assess,language_hint
        r['language_hint']=r.get('language_hint') or language_hint(text)
        assessed=assess(text,r.get('sentiment'),r.get('model_confidence'))
        if not r['language_reasons']:r['language_reasons']=assessed['reasons']
        r['mixed_opinion']=bool(r.get('mixed_opinion') or assessed['mixed'])
        supplied=r.get('analysis_method')=='saved_label' or (r.get('sentiment') and not r.get('model_label'))
        tags=[]
        if r['record_type']=='comment' and not r['excluded'] and not r['review_current'] and text.strip():
            if not r.get('sentiment'):tags.append('pending')
            if supplied:tags.append('imported')
            if r['mixed_opinion']:tags.append('mixed')
            if r['language_hint'] in ('Thai script','Thai + Malay/English cues','Malay regional/dialect cues','Other script / review language'):
                tags.append('language')
            if not supplied and ((r.get('model_confidence') is not None and r['model_confidence']<.60)
                    or (r.get('language_review') or assessed['needs_review']) and not r['mixed_opinion'] and 'language' not in tags):
                tags.append('uncertain')
        r['queue_tags']=tags
        results.append(r)
    return results


def owned_import(db,uid,run_id,group=None):
    run=db.execute("SELECT * FROM collection_runs WHERE id=? AND user_id=? AND source_type='csv_import'",(run_id,uid)).fetchone()
    if run is None or group and run['dataset_group']!=group:abort(404)
    return dict(run)


def import_result(db,uid,run_id,group):
    run=owned_import(db,uid,run_id,group)
    rows=db.execute('''SELECT sm.id,sm.record_type,CASE WHEN sm.record_type='post'
        THEN COALESCE(NULLIF(TRIM(sm.post_caption),''),sm.comment_text) ELSE sm.comment_text END AS text,
        sa.sentiment,ln.method,ml.id AS model_id,COALESCE(q.excluded,0) AS excluded,
        EXISTS(SELECT 1 FROM sentiment_reviews sr WHERE sr.record_id=sm.id AND sr.user_id=sm.user_id
            AND sr.active=1 AND sm.record_type='comment' AND sr.reviewed_text=sm.comment_text) AS human_reviewed
        FROM import_record_links link JOIN social_media_data sm ON sm.id=link.record_id AND sm.user_id=link.user_id
        LEFT JOIN sentiment_analysis sa ON sa.social_media_data_id=sm.id
        LEFT JOIN sentiment_language_notes ln ON ln.record_id=sm.id AND ln.user_id=sm.user_id
        LEFT JOIN sentiment_predictions ml ON ml.social_media_data_id=sm.id AND ml.user_id=sm.user_id AND ml.model_name='existing_ml'
        LEFT JOIN quality_decisions q ON q.record_id=sm.id AND q.user_id=sm.user_id
        WHERE link.run_id=? AND link.user_id=?''',(run_id,uid)).fetchall()
    counts=dict(automatic=0,supplied=0,reviewed=0,pending=0,excluded=0)
    for row in rows:
        if row['excluded']:counts['excluded']+=1;continue
        if not (row['text'] or '').strip():continue
        if row['sentiment'] not in ('positive','negative','neutral'):counts['pending']+=1
        elif row['human_reviewed']:counts['reviewed']+=1
        elif row['method']=='saved_label' or row['model_id'] is None:counts['supplied']+=1
        else:counts['automatic']+=1
    return {**run,**counts,'retained':len(rows)}


def coverage(db,uid,main,end=None):
    rows=[dict(r) for r in db.execute(f'''SELECT sm.record_type,sm.published_at,{"COALESCE(NULLIF(TRIM(sm.business_name),''),sm.competitor_name)"} AS business,
        sa.sentiment FROM social_media_data sm LEFT JOIN sentiment_analysis sa ON sa.social_media_data_id=sm.id
        WHERE sm.user_id=? AND {EXCLUDED_SQL}''',(uid,))]
    end=end or date.today()
    comments=[r for r in rows if r['record_type']=='comment']
    analysed=[r for r in comments if r['sentiment'] in ('positive','negative','neutral')]
    dated=[(r,valid_day(r['published_at'])) for r in analysed if valid_day(r['published_at']) and valid_day(r['published_at'])<=date.today()]
    main_days=[d for r,d in dated if r['business']==main]
    latest=max(main_days,default=None)
    current=sum(end-timedelta(days=6)<=d<=end for d in main_days)
    previous_week=sum(end-timedelta(days=13)<=d<=end-timedelta(days=7) for d in main_days)
    baseline=sum(end-timedelta(days=27)<=d<=end-timedelta(days=7) for d in main_days)
    return dict(total=len(rows),comments=len(comments),analysed=len(analysed),dated=len(dated),
                undated=sum(not valid_day(r['published_at']) for r in comments),latest=latest,current=current,
                baseline=baseline,previous_week=previous_week,weekly_ready=current>=5 and previous_week>=5,radar_ready=current>=10 and baseline>=20,
                latest_age=(date.today()-latest).days if latest else None,
                excluded=db.execute('SELECT COUNT(*) FROM quality_decisions WHERE user_id=? AND excluded=1',(uid,)).fetchone()[0])


def snapshot_evidence(db,uid,ids):
    parsed=[]
    for value in ids[:50]:
        try: parsed.append(int(value))
        except (TypeError,ValueError): raise ValueError('Invalid evidence record.')
    if not parsed: return []
    rows=db.execute(f'''SELECT sm.id,sm.platform,sm.comment_text,sm.published_at,COALESCE(sm.business_name,sm.competitor_name) AS business_name
        FROM social_media_data sm WHERE sm.user_id=? AND sm.id IN ({','.join('?' for _ in parsed)}) AND {EXCLUDED_SQL}''',[uid,*parsed]).fetchall()
    if {r['id'] for r in rows}!=set(parsed): raise ValueError('Evidence must be available records from your workspace.')
    return [dict(r) for r in rows]


def register_improvements(app,api):
    def csrf():
        return session.setdefault('workspace_review_csrf',secrets.token_urlsafe(32))
    def check_csrf():
        if not secrets.compare_digest(csrf().encode(),request.form.get('csrf_token','').encode()): abort(400)
    def audit(db,uid,rid,kind,before,after):
        db.execute('INSERT INTO workspace_review_history(user_id,record_id,kind,before_json,after_json,changed_at) VALUES (?,?,?,?,?,?)',(uid,rid,kind,json.dumps(before),json.dumps(after),now()))

    @app.context_processor
    def workspace_guidance():
        uid=session.get('user_id')
        if not uid: return {}
        db=api.get_db()
        if 'workspace_coverage' not in g:
            end=valid_day(request.args.get('end')) or date.today()
            if end.year<1901: end=date.today()
            g.workspace_coverage=coverage(db,uid,api.current_main_business(),end)
        state=db.execute('SELECT dismissed FROM workspace_onboarding WHERE user_id=?',(uid,)).fetchone()
        has_records=bool(db.execute('SELECT 1 FROM social_media_data WHERE user_id=? LIMIT 1',(uid,)).fetchone())
        return dict(workspace_has_records=has_records,workspace_coverage=g.workspace_coverage,workspace_guide_dismissed=bool(state and state[0]),workspace_review_token=csrf(),workspace_main_business=api.current_main_business())

    @app.route('/data-review',methods=['GET','POST'])
    @api.login_required
    def data_review():
        db,uid=api.get_db(),session['user_id']
        tab=request.args.get('tab','quality')
        if tab not in ('quality','sentiment'): abort(400)
        run_id=request.args.get('import_run',type=int)
        if request.args.get('import_run') and run_id is None:abort(400)
        selected_import=owned_import(db,uid,run_id) if run_id is not None else None
        error=None
        if request.method=='POST':
            check_csrf()
            db.execute('BEGIN IMMEDIATE')
            rid=request.form.get('record_id',type=int)
            row=db.execute('SELECT * FROM social_media_data WHERE id=? AND user_id=?',(rid,uid)).fetchone()
            if not row: abort(404)
            if selected_import and not db.execute('SELECT 1 FROM import_record_links WHERE run_id=? AND record_id=? AND user_id=?',(run_id,rid,uid)).fetchone():abort(404)
            action=request.form.get('action')
            note=request.form.get('note','').strip()
            if len(note)>1000: abort(400,'Keep review notes under 1,000 characters.')
            if action=='quality':
                excluded=request.form.get('decision')
                if excluded not in ('include','exclude'): abort(400)
                previous=db.execute('SELECT * FROM quality_decisions WHERE record_id=? AND user_id=?',(rid,uid)).fetchone()
                after=dict(excluded=int(excluded=='exclude'),note=note)
                db.execute('''INSERT INTO quality_decisions(record_id,user_id,excluded,note,updated_at) VALUES (?,?,?,?,?)
                    ON CONFLICT(record_id) DO UPDATE SET excluded=excluded.excluded,note=excluded.note,updated_at=excluded.updated_at''',(rid,uid,after['excluded'],note,now()))
                audit(db,uid,rid,'quality',dict(previous) if previous else {},after)
                flash('Record excluded from analytics. It remains saved and can be included again.' if after['excluded'] else 'Record included in analytics.','success')
            elif action in ('review','reset-review'):
                if row['record_type']!='comment' or not (row['comment_text'] or '').strip(): abort(400)
                previous=db.execute('SELECT * FROM sentiment_reviews WHERE record_id=? AND user_id=?',(rid,uid)).fetchone()
                current=db.execute('SELECT sentiment FROM sentiment_analysis WHERE social_media_data_id=?',(rid,)).fetchone()
                original=previous['original_label'] if previous and previous['reviewed_text']==row['comment_text'] else current[0] if current else None
                if action=='reset-review':
                    if not previous: abort(404)
                    if previous['reviewed_text']!=row['comment_text']: abort(409,'Source text changed. Review the current comment instead.')
                    db.execute('UPDATE sentiment_reviews SET active=0,approved=0 WHERE record_id=? AND user_id=?',(rid,uid))
                    if original: db.execute('UPDATE sentiment_analysis SET sentiment=? WHERE social_media_data_id=?',(original,rid))
                    else: db.execute('DELETE FROM sentiment_analysis WHERE social_media_data_id=?',(rid,))
                    after=dict(active=0)
                else:
                    label=request.form.get('label')
                    if label not in api.SENTIMENT_LABELS: abort(400)
                    if request.form.get('source_text')!=row['comment_text']: abort(409,'The comment changed. Reload before reviewing it.')
                    approved=int(request.form.get('approved')=='1')
                    language=request.form.get('language_or_dialect','').strip()
                    if language not in ('','Malay','English','Malay-English / Rojak','Kelantan Malay','Thai','Other / unsure'):abort(400)
                    db.execute('''INSERT INTO sentiment_reviews(record_id,user_id,reviewed_text,original_label,label,approved,active,note,reviewed_at)
                        VALUES (?,?,?,?,?,?,1,?,?) ON CONFLICT(record_id) DO UPDATE SET reviewed_text=excluded.reviewed_text,
                        original_label=excluded.original_label,label=excluded.label,approved=excluded.approved,active=1,note=excluded.note,reviewed_at=excluded.reviewed_at''',
                        (rid,uid,row['comment_text'],original,label,approved,note,now()))
                    db.execute('UPDATE sentiment_reviews SET language_or_dialect=? WHERE record_id=? AND user_id=?',(language,rid,uid))
                    db.execute('''INSERT INTO sentiment_analysis(social_media_data_id,sentiment) VALUES (?,?)
                        ON CONFLICT(social_media_data_id) DO UPDATE SET sentiment=excluded.sentiment''',(rid,label))
                    after=dict(label=label,approved=approved,active=1,language_or_dialect=language)
                audit(db,uid,rid,'sentiment',dict(previous) if previous else {},after)
                flash('Review saved. Original model predictions are unchanged.','success')
            else: abort(400)
            db.commit()
            if action in ('review','reset-review'):
                _,csv_error=api.refresh_master_dataset(db)
                if csv_error: flash('Review saved, but the master CSV could not be refreshed.','error')
            if action=='review' and tab=='sentiment' and request.form.get('queue_continue')=='1':
                state=request.args.get('state','needs-review')
                if state not in QUEUE_FILTERS and state!='unreviewed':state='needs-review'
                return redirect(url_for('data_review',tab=tab,state=state,q=request.args.get('q','')[:200],import_run=run_id,review_next='1'))
            return redirect(url_for('data_review',tab=tab,record_id=rid,import_run=run_id))
        rows=quality_flags(rows_for_review(db,uid))
        if selected_import:
            linked={r[0] for r in db.execute('SELECT record_id FROM import_record_links WHERE run_id=? AND user_id=?',(run_id,uid))}
            rows=[r for r in rows if r['id'] in linked]
        total=len(rows)
        flagged=sum(bool(r['flags']) for r in rows)
        excluded=sum(r['excluded'] for r in rows)
        state=request.args.get('state','flagged' if tab=='quality' else 'needs-review')
        if state not in ('all','flagged','excluded','unreviewed','reviewed',*QUEUE_FILTERS): abort(400)
        query=request.args.get('q','').strip()[:200]
        rid=request.args.get('record_id',type=int)
        visible=[r for r in rows if (tab!='sentiment' or r['record_type']=='comment')
                 and (not rid or r['id']==rid)
                 and (rid or matches_review_state(r,state))
                 and (not query or query.casefold() in ((r['comment_text'] or '')+' '+(r['post_caption'] or '')+' '+r['business']).casefold())]
        size=20; pages=max(1,(len(visible)+size-1)//size); page=max(1,min(pages,request.args.get('page',1,type=int)))
        history=[]
        if rid: history=[dict(r) for r in db.execute('SELECT kind,after_json,changed_at FROM workspace_review_history WHERE user_id=? AND record_id=? ORDER BY id DESC LIMIT 10',(uid,rid))]
        displayed=visible[(page-1)*size:page*size]
        counts={key:sum(bool(r['queue_tags']) if key=='needs-review' else key in r['queue_tags'] for r in rows) for key in QUEUE_FILTERS}
        return render_template('dashboard.html',active_page='review',page_title='Data Review',review_rows=displayed,review_tab=tab,
            review_token=csrf(),review_total=total,review_flagged=flagged,review_excluded=excluded,review_state=state,review_q=query,review_page=page,review_pages=pages,review_history=history,
            review_queue_filters=QUEUE_FILTERS,review_queue_counts=counts,review_match_count=len(visible),review_import=selected_import,
            review_import_id=run_id,review_focus_id=displayed[0]['id'] if displayed and request.args.get('review_next')=='1' else None)

    @app.get('/data-review/export-reviewed.csv')
    @api.login_required
    def export_reviewed():
        db,uid=api.get_db(),session['user_id']
        rows=db.execute(f'''SELECT sm.id,sm.comment_text,r.label,r.language_or_dialect FROM sentiment_reviews r JOIN social_media_data sm ON sm.id=r.record_id
            WHERE r.user_id=? AND sm.user_id=r.user_id AND r.active=1 AND r.approved=1 AND r.reviewed_text=sm.comment_text AND {EXCLUDED_SQL} ORDER BY sm.id''',(uid,)).fetchall()
        output=io.StringIO(); writer=csv.writer(output); writer.writerow(('comment_text','sentiment','review_status','source','record_id','language_or_dialect'))
        for r in rows:
            text=r['comment_text']
            # Spreadsheet formula protection; prefix is not a training label.
            if text.lstrip().startswith(('=','+','-','@')): text="'"+text
            writer.writerow((text,r['label'],'approved','human_reviewed',r['id'],r['language_or_dialect']))
        return Response('\ufeff'+output.getvalue(),mimetype='text/csv',headers={'Content-Disposition':'attachment; filename="reviewed_sentiment.csv"'})

    @app.route('/getting-started',methods=['GET','POST'])
    @api.login_required
    def getting_started():
        db,uid=api.get_db(),session['user_id']
        if request.method=='POST':
            check_csrf()
            if request.form.get('action') not in ('dismiss','show'): abort(400)
            db.execute('INSERT INTO workspace_onboarding(user_id,dismissed) VALUES (?,?) ON CONFLICT(user_id) DO UPDATE SET dismissed=excluded.dismissed',(uid,int(request.form['action']=='dismiss')))
            db.commit(); return redirect(url_for('dashboard'))
        info=coverage(db,uid,api.current_main_business())
        reviewed=db.execute('SELECT COUNT(*) FROM sentiment_reviews r JOIN social_media_data sm ON sm.id=r.record_id WHERE r.user_id=? AND r.active=1 AND r.reviewed_text=sm.comment_text',(uid,)).fetchone()[0]
        decisions=db.execute('SELECT COUNT(*) FROM quality_decisions WHERE user_id=?',(uid,)).fetchone()[0]
        return render_template('dashboard.html',active_page='onboarding',page_title='Getting Started',guide_token=csrf(),guide_reviewed=reviewed,guide_decisions=decisions,guide_coverage=info)

    @app.post('/insight-actions')
    @api.login_required
    def insight_action():
        check_csrf()
        from strategy_lab import ACTIONS
        from strategy_tools import text_field
        uid,db=session['user_id'],api.get_db()
        theme=request.form.get('theme')
        if theme not in ACTIONS: abort(400)
        try:
            evidence=snapshot_evidence(db,uid,request.form.getlist('evidence_id'))
            action=text_field(request.form,'action_text','Action',2000)
        except ValueError as error: abort(400,str(error))
        db.execute('''INSERT INTO strategy_tasks(user_id,theme,status,action_text,evidence_json,source) VALUES (?,?,'Planned',?,?,?)
            ON CONFLICT(user_id,theme) DO UPDATE SET status='Planned',completed_at=NULL,action_text=excluded.action_text,evidence_json=excluded.evidence_json,source=excluded.source''',
            (uid,theme,action,json.dumps(evidence),'Strategy Workbench'))
        db.commit(); flash('Action saved with its supporting record references.','success')
        return redirect(url_for('strategy_lab',_anchor='action-board'))

    @app.route('/studies/<kind>/<int:study_id>',methods=['GET','POST'])
    @api.login_required
    def edit_study(kind,study_id):
        if kind not in ('campaign','experiment'): abort(404)
        from strategy_tools import parse_date,text_field
        uid,db=session['user_id'],api.get_db(); init_studies(db)
        table={'campaign':'strategy_campaigns','experiment':'strategy_experiments'}[kind]
        row=db.execute(f'SELECT * FROM {table} WHERE id=? AND user_id=?',(study_id,uid)).fetchone()
        if not row: abort(404)
        study=dict(row); error=None
        if request.method=='POST':
            check_csrf()
            if request.form.get('version',type=int)!=study['version']: abort(409,'This study changed. Reload before saving.')
            try:
                action=request.form.get('action')
                updates={}
                if action in ('archive','restore'): updates['archived']=int(action=='archive')
                elif action=='edit':
                    updates['title']=text_field(request.form,'title','Title')
                    a,b=parse_date(request.form.get('start_date')),parse_date(request.form.get('end_date'))
                    if not 1<=(b-a).days+1<=90: raise ValueError('Choose a valid 1–90 day period.')
                    updates.update(start_date=a.isoformat(),end_date=b.isoformat(),notes=request.form.get('notes','').strip())
                    if len(updates['notes'])>2000: raise ValueError('Notes must be at most 2,000 characters.')
                    if kind=='experiment':
                        import math
                        updates['action']=text_field(request.form,'action_text','Action',2000)
                        try: target=float(request.form.get('target',''))
                        except ValueError: raise ValueError('Enter a target from 0 to 100.')
                        if not math.isfinite(target) or not 0<=target<=100: raise ValueError('Enter a target from 0 to 100.')
                        updates['target']=target
                else: abort(400)
                updates['version']=study['version']+1
                cursor=db.execute(f"UPDATE {table} SET {','.join(name+'=?' for name in updates)} WHERE id=? AND user_id=? AND version=?",[*updates.values(),study_id,uid,study['version']])
                if cursor.rowcount!=1: abort(409)
                after={**study,**updates}
                db.execute('INSERT INTO strategy_study_history(user_id,kind,study_id,before_json,after_json,changed_at) VALUES (?,?,?,?,?,?)',(uid,kind,study_id,json.dumps(study),json.dumps(after),now()))
                db.commit()
                label=kind.title()
                message=(f'{label} archived. You can restore it from Archived studies.' if action=='archive'
                         else f'{label} restored to active studies.' if action=='restore'
                         else 'Experiment updated. Original baseline preserved.' if kind=='experiment'
                         else 'Campaign updated.')
                flash(message,'success')
                return redirect(url_for('edit_study',kind=kind,study_id=study_id))
            except ValueError as exc:
                db.rollback(); error=str(exc)
        history=[dict(r) for r in db.execute('SELECT * FROM strategy_study_history WHERE user_id=? AND kind=? AND study_id=? ORDER BY id DESC LIMIT 20',(uid,kind,study_id))]
        evidence=json.loads(study.get('evidence_json') or '[]')
        for item in evidence:
            for pattern,replacement in api.FEEDBACK_PRIVATE_TEXT:
                item['comment_text']=pattern.sub(replacement,item.get('comment_text') or '')
        return render_template('dashboard.html',active_page='study-edit',page_title='Manage Study',study=study,study_kind=kind,study_history=history,study_error=error,study_token=csrf(),study_form=request.form if error else study,study_evidence=evidence),422 if error else 200
