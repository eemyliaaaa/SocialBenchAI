"""Build one report document and render it for HTML or paginated PDF."""

import base64
import math
from datetime import date
from io import BytesIO
from pathlib import Path
from xml.sax.saxutils import escape


INK = "#292D45"
MUTED = "#5E6580"
BLUE = "#6485F5"
INDIGO = "#5368C5"
PURPLE = "#9950B5"
LAVENDER = "#E8EAF8"
BORDER = "#E5E7F0"
POSITIVE = "#27A879"
NEGATIVE = "#E65B78"
SENTIMENT = (("positive", "Positive", POSITIVE), ("negative", "Negative", NEGATIVE), ("neutral", "Neutral", BLUE))
MAX_CHART_ROWS = 8


def metric(value):
    return "Unavailable" if value is None else f"{value:,}"


def paragraph(text):
    return {"kind": "paragraph", "text": text}


def table(title, columns, rows, numeric_from=1, weights=None):
    return {"kind": "table", "title": title, "headers": columns, "rows": rows,
            "numeric_from": numeric_from, "weights": weights}


def figure(title, variant, rows, series, note=""):
    return {"kind": "figure", "title": title, "variant": variant, "rows": rows, "series": series, "note": note}


def _counts_row(row):
    return [row["label"], metric(row["posts"]), metric(row["comments"]), metric(row["records"]),
            metric(row["total"]), metric(row["text_items"] - row["total"])]


def _engagement_row(row):
    return [row["label"], *(metric(row[key]) for key in ("likes", "shares", "views", "interactions"))]


def _sentiment_row(row, label):
    return [label, metric(row["total"]), *(
        f"{row['counts'][key]:,} ({row['percentages'][key]:.1f}%)" if row["total"] else "Unavailable"
        for key, *_ in SENTIMENT
    )]


def build_document(report, insight=None, insight_notice=None):
    """Describe report content independently of the output format."""
    totals = report["totals"]
    benchmark = report["filters"]["report_type"] == "benchmark"
    platforms = report["platforms"]
    businesses = report["businesses"]
    groups = businesses if benchmark else platforms
    chart_groups = groups[:MAX_CHART_ROWS]
    chart_note = ("The chart shows the first eight groups. The table includes the full selection."
                  if len(groups) > len(chart_groups) else "")
    included = report["show_sections"]
    charts = report["show_charts"]
    sections = []

    def add(key, title, blocks):
        sections.append({"key": key, "title": title, "blocks": blocks})

    analysed = totals["total"]
    pending = totals["text_items"] - analysed
    sample_label = "analysed text item" if analysed == 1 else "analysed text items"
    summary = [
        ("Posts", metric(totals["posts"])),
        ("Comments", metric(totals["comments"])),
        ("Recorded interactions", metric(totals["interactions"])),
        ("Analysed text items", metric(analysed)),
    ]
    intro = (
        f"The selected records contain {totals['posts']:,} posts and {totals['comments']:,} comments "
        f"({totals['records']:,} records in total). "
        f"The sentiment sample contains {analysed:,} {sample_label}, including "
        f"{report['analysed_comments']:,} customer comments."
    )
    if benchmark:
        observed = sum(row["records"] > 0 for row in businesses)
        intro += f" The report covers {observed:,} of {len(businesses):,} selected businesses with saved records."
    executive = [{"kind": "metrics", "items": summary}, paragraph(intro)]
    if len(report["scope"]) > 6 and "coverage" not in included:
        executive.append(table("Businesses included", ["Business"], [[name] for name in report["scope"]]))
    add("executive", "Executive Summary", executive)

    if "coverage" in included:
        collected_from, collected_to = report["collected_from"], report["collected_to"]
        collected_period = (collected_from if collected_from == collected_to else f"{collected_from} to {collected_to}")
        undated = totals["records"] - report["dated_records"]
        scope = [paragraph(
            f"{report['dated_records']:,} records in scope have a publication date and {undated:,} do not. "
            f"The separate collection period for these records is {collected_period or 'unavailable'}."
        )]
        if benchmark:
            scope.append(table("Businesses included", ["Business", "Role", "Posts", "Comments", "Records", "Analysed", "Pending"],
                               [[row["label"], "Main business" if row["is_main"] else "Competitor",
                                 *(metric(row[key]) for key in ("posts", "comments", "records", "total")),
                                 metric(row["text_items"] - row["total"])]
                               for row in businesses], 2, [1.96, 1.18, .72, 1.08, .83, .9, .83]))
        scope.append(table("Platform coverage", ["Platform", "Posts", "Comments", "Records", "Analysed", "Pending"],
                           [_counts_row(row) for row in platforms], 1, [1.6, .9, 1, 1, 1, 1]))
        if benchmark and len(platforms) > 1:
            scope.append(table("Coverage by business and platform",
                               ["Business", "Platform", "Posts", "Comments", "Analysed", "Pending"],
                               [[row["display_name"], report["platform_labels"].get(row["platform"], row["platform"].title()),
                                 metric(row["total_posts"]), metric(row["total_comments"]),
                                 metric(sum(row[key] for key, *_ in SENTIMENT)),
                                 metric(row["total_text_items"] - sum(row[key] for key, *_ in SENTIMENT))]
                                for row in report["rows"]], 2, [2.25, 1.15, .75, .99, .9, .9]))
        if charts and totals["records"]:
            scope.append(figure("Posts and comments by business" if benchmark else "Posts and comments by platform",
                                "bars", chart_groups, [("posts", "Posts", BLUE), ("comments", "Comments", PURPLE)], chart_note))
        add("coverage", "Data Collection and Activity", scope)

    if "engagement" in included:
        engagement = [paragraph(
            f"Recorded totals are {metric(totals['likes'])} likes, {metric(totals['shares'])} shares "
            f"and {metric(totals['views'])} views. Likes were recorded for {totals['likes_recorded']:,} "
            f"records and shares for {totals['shares_recorded']:,}. Interactions add the recorded likes and shares."
        ), table("Engagement by platform", ["Platform", "Likes", "Shares", "Views", "Interactions"],
                 [_engagement_row(row) for row in platforms], 1, [1.65, 1, 1, 1, 1.15])]
        if benchmark:
            engagement.append(table("Engagement by business", ["Business", "Likes", "Shares", "Views", "Interactions"],
                                    [_engagement_row(row) for row in businesses], 1, [1.95, 1, 1, 1, 1.12]))
        if benchmark and len(platforms) > 1:
            engagement.append(table("Engagement by business and platform",
                                    ["Business", "Platform", "Likes", "Shares", "Views"],
                                    [[row["display_name"], report["platform_labels"].get(row["platform"], row["platform"].title()),
                                      *(metric(row[f"total_{key}"] if row[f"{key}_metric_count"] else None)
                                        for key in ("likes", "shares", "views"))] for row in report["rows"]],
                                    2, [2.05, 1.1, 1, 1, 1]))
        available = [row for row in groups if row["interactions"] is not None]
        if available:
            largest = max(row["interactions"] for row in available)
            leaders = ", ".join(row["label"] for row in available if row["interactions"] == largest)
            engagement.append(paragraph(f"{leaders} recorded the highest interaction total ({largest:,}) among the groups with recorded metrics in this report. Coverage varies by group."))
            gap = report.get("engagement_comparison", [])
            if charts and gap:
                engagement.append(figure(
                    "Engagement gap on matching platforms", "dumbbell", gap[:MAX_CHART_ROWS],
                    [("main", report["main_business"], BLUE), ("other", "Competitor", PURPLE)],
                    "Average recorded likes and shares per post, with sample sizes. Each comparison uses the same platforms "
                    "and posts with both metrics recorded." + (
                        f" First {MAX_CHART_ROWS} of {len(gap)} eligible comparisons shown." if len(gap) > MAX_CHART_ROWS else ""
                    ),
                ))
            elif charts:
                engagement.append(figure("Recorded interactions by business" if benchmark else "Recorded interactions by platform",
                                         "bars", available[:MAX_CHART_ROWS], [("interactions", "Likes plus shares", INDIGO)],
                                         chart_note if len(available) > MAX_CHART_ROWS else "Only groups with recorded interaction metrics appear in this chart."))
        else:
            engagement.append(paragraph("The selected records have no recorded likes or shares."))
        add("engagement", "Engagement and Platform Performance", engagement)

    if "sentiment" in included:
        sentiments = [
            paragraph(f"Sentiment shares use the {analysed:,} analysed text items. {pending:,} text items are pending. "
                      f"Trends use {report['analysed_dated']:,} analysed items with publication dates."),
            table("Sentiment count and share", ["Group", "Analysed", "Positive", "Negative", "Neutral"],
                  [_sentiment_row(totals, "Overall")] + (
                      [_sentiment_row(row, row["label"]) for row in businesses] if benchmark else []
                  ), 1, [1.9, .9, 1.15, 1.15, 1.15]),
        ]
        if charts and analysed:
            sentiments.append(figure("Sentiment share by business" if benchmark else "Overall sentiment distribution",
                                     "shares" if benchmark else "donut",
                                     [dict(row, **row["counts"]) for row in chart_groups] if benchmark else [totals["counts"]],
                                     SENTIMENT, chart_note if benchmark else "Shares are based on analysed items in scope."))
        timeline = report["timeline"]
        if timeline:
            if charts:
                trend = figure("Sentiment trends by publication date", "trend", timeline, SENTIMENT,
                               f"Counts are grouped by calendar {report['trend_period']}.")
                sentiments.append({**trend, "period": report["trend_period"]})
            displayed = timeline[-6:] if charts else timeline
            sentiments.append(table("Most recent dated periods" if len(displayed) < len(timeline) else "Dated sentiment counts",
                                    ["Period starting", "Positive", "Negative", "Neutral"],
                                    [[row["date"], *(metric(row[key]) for key, *_ in SENTIMENT)] for row in displayed]))
        else:
            sentiments.append(paragraph("There are no analysed text items with publication dates in this view."))
        add("sentiment", "Sentiment Analysis", sentiments)

    if "feedback" in included:
        feedback = [paragraph(f"This section uses {report['analysed_comments']:,} analysed customer comments.")]
        if benchmark:
            feedback.append(table("Customer feedback by business", ["Business", "Analysed", "Positive", "Negative", "Neutral"],
                                  [_sentiment_row(row["feedback"], row["label"]) for row in businesses],
                                  1, [1.9, .9, 1.15, 1.15, 1.15]))
        if report["themes"]:
            feedback.append(table("Common customer feedback themes",
                                  ["Theme", "Comments", "Positive", "Negative", "Neutral"],
                                  [[item["label"], *(metric(item[key]) for key in ("count", "positive", "negative", "neutral"))]
                                   for item in report["themes"]], 1, [1.9, 1, 1, 1, 1]))
            feedback.append(paragraph("Each theme occurs in at least two analysed comments. One comment can match multiple topics."))
        else:
            feedback.append(paragraph("No topic occurs in at least two analysed customer comments in this view."))
        recommendations = []
        focus = max(report["themes"], key=lambda item: item["main_negative"], default=None)
        main_feedback = next((row["feedback"]["total"] for row in businesses if row["is_main"]), 0)
        if focus and main_feedback >= 10 and focus["main_negative"] >= 3:
            recommendations.append(f"Review the {focus['main_negative']:,} negative comments mentioning "
                                   f"{focus['label'].lower()} out of {main_feedback:,} analysed comments for "
                                   "Suwarin Jinda Cafe. Verify repeated details before acting.")
        if pending:
            recommendations.append(f"Analyse the {pending:,} pending text items before drawing stronger conclusions about sentiment.")
        if totals["interactions"] is None:
            recommendations.append("Capture likes and shares during future data collection to support engagement comparisons.")
        if benchmark and any(not row["records"] for row in businesses):
            recommendations.append("Collect records for businesses with no coverage in this period before comparing their results.")
        feedback.append({"kind": "notes", "title": "Recommendations", "items": recommendations or [
            "The selected evidence does not support a specific operational recommendation."
        ]})
        add("feedback", "Customer Feedback and Improvement Opportunities" if benchmark else "Customer Feedback Analysis", feedback)

    if report["include_ai"]:
        add("insights", "AI-Powered Insights", [paragraph(insight or insight_notice or "A generated summary is unavailable.")])

    conclusion = (
        f"The report reflects {totals['records']:,} saved records under the selected filters. "
        "Engagement figures describe recorded activity. Sentiment figures reflect the analysed sample, "
        "and dated trends use the records with known publication dates."
    )
    if benchmark:
        conclusion += " Use the business-level sample sizes and platform coverage when interpreting differences."
    add("conclusion", "Conclusion", [paragraph(conclusion)])
    return {
        **{key: report[key] for key in ("title", "period", "generated", "scope", "platform_label")},
        "description": ("A comparison of recorded social media activity, engagement and customer sentiment."
                        if benchmark else "A review of recorded social media activity, engagement and customer sentiment."),
        "sections": sections,
    }


def _short_label(label, limit=24):
    return label if len(label) <= limit else label[:limit - 3] + "..."


def _chart(block, fonts=("Helvetica", "Helvetica-Bold")):
    """Draw labelled vector charts once for both output formats."""
    from reportlab.graphics.shapes import Circle, Drawing, Line, Rect, String, Wedge
    from reportlab.lib.colors import HexColor, white

    rows, series, variant = block["rows"], block["series"], block["variant"]
    width = 500
    height = 142 if variant == "donut" else 154 if variant == "trend" else max(90, 42 + 19 * len(rows))
    drawing = Drawing(width, height)

    def text(x, y, label, size=9, color=MUTED, anchor="start", bold=False):
        drawing.add(String(x, y, str(label), fontSize=size, fillColor=HexColor(color), textAnchor=anchor,
                           fontName=fonts[bold]))

    def rect(x, y, w, h, color):
        if w > 0:
            drawing.add(Rect(x, y, w, h, fillColor=HexColor(color), strokeColor=None))

    def line(x1, y1, x2, y2, color=BORDER, dash=None):
        drawing.add(Line(x1, y1, x2, y2, strokeColor=HexColor(color), strokeWidth=1.4 if dash else .8,
                         strokeDashArray=dash))

    if variant == "donut":
        counts = rows[0]
        total = sum(counts.values())
        angle = 90
        for key, _, color in series:
            sweep = 360 * counts[key] / total
            if sweep:
                drawing.add(Wedge(152, 72, 60, angle, angle + sweep, fillColor=HexColor(color),
                                  strokeColor=white, strokeWidth=1.3))
            angle += sweep
        drawing.add(Circle(152, 72, 43, fillColor=white, strokeColor=None))
        text(152, 70, f"{total:,}", 20, INK, "middle", True)
        text(152, 54, "Analysed items", 9, anchor="middle")
        for index, (key, label, color) in enumerate(series):
            y = 103 - 27 * index
            rect(263, y - 1, 9, 9, color)
            text(282, y, label, 10, INK)
            text(425, y, f"{counts[key]:,}  /  {100 * counts[key] / total:.1f}%", 10, INK, "end", True)
        return drawing

    for index, (_, label, color) in enumerate(series):
        start = 52 + index * 126
        rect(start, 6, 9, 7, color)
        text(start + 14, 5, label)

    if variant == "dumbbell":
        left, span = 142, 235
        maximum = max(1, math.ceil(max(row[key] for row in rows for key in ("main", "other"))))
        text(left, 22, "0", 8, anchor="middle")
        text(left + span, 22, metric(maximum), 8, anchor="middle")
        for index, row in enumerate(rows):
            y = height - 14 - index * 19
            text(3, y - 2, _short_label(row["label"], 25), 9, INK)
            line(left, y, left + span, y)
            a, b = (left + span * row[key] / maximum for key in ("main", "other"))
            line(a, y, b, y, INDIGO)
            if a == b:
                drawing.add(Circle(a, y, 4, fillColor=HexColor(BLUE), strokeColor=None))
                drawing.add(Circle(a, y, 2, fillColor=HexColor(PURPLE), strokeColor=None))
            else:
                for x, (_, _, color) in zip((a, b), series):
                    drawing.add(Circle(x, y, 3.7, fillColor=HexColor(color), strokeColor=white, strokeWidth=.7))
            text(494, y - 2, f"{row['main']:.1f} (n={row['main_sample']}) · {row['other']:.1f} (n={row['other_sample']})", 7.6, INK, "end")
        return drawing

    if variant == "trend":
        days = [date.fromisoformat(row["date"]).toordinal() for row in rows]
        start, end = min(days), max(days)
        peak = max(row[key] for row in rows for key, *_ in series)
        step = max(1, math.ceil(peak / 4))
        maximum = step * 4
        x_pos = lambda day: 260 if end == start else 51 + 418 * (day - start) / (end - start)
        y_pos = lambda value: 45 + 96 * value / maximum
        for tick in range(5):
            y = y_pos(tick * step)
            line(51, y, 469, y)
            text(43, y - 3, f"{tick * step:,}", anchor="end")
        limit = min(5, end - start + 1)
        axis = [start] if limit == 1 else [round(start + (end - start) * index / (limit - 1)) for index in range(limit)]
        for day in axis:
            text(x_pos(day), 28, date.fromordinal(day).isoformat(), 8, anchor="middle")
        period_gap = {"day": 1, "week": 7, "month": 31}[block["period"]]
        for index, (key, _, color) in enumerate(series):
            points = [(x_pos(day), y_pos(row[key])) for day, row in zip(days, rows)]
            for idx, ((x1, y1), (x2, y2)) in enumerate(zip(points, points[1:])):
                if days[idx + 1] - days[idx] <= period_gap:
                    line(x1, y1, x2, y2, color, ([9, .1], [4, 2], [1, 2])[index])
            for x, y in points:
                drawing.add(Circle(x, y, 1.7, fillColor=HexColor(color), strokeColor=None))
        return drawing

    left, bar_width = 154, 259
    max_value = max((row[key] or 0 for row in rows for key, *_ in series), default=0)
    for index, row in enumerate(rows):
        y = height - 20 - index * 19
        text(3, y + 1, _short_label(row["label"]), 9, INK)
        rect(left, y - 1, bar_width, 10, "#F0F2FA")
        if variant == "shares":
            analysed = row["total"]
            if not analysed:
                text(left + 7, y, "No analysed items", 8)
            cursor = left
            for key, _, color in series:
                w = bar_width * row[key] / analysed if analysed else 0
                rect(cursor, y - 1, w, 10, color)
                cursor += w
            text(423, y + 1, f"n={analysed:,}", 8)
        else:
            for i, (key, _, color) in enumerate(series):
                value = row[key]
                tick_y = y - (7 * i) + (4 if len(series) == 2 else 0)
                if value is None:
                    text(left + 5, tick_y - 1, "Unavailable", 8)
                    continue
                w = (bar_width - 22) * value / max_value if max_value else 0
                rect(left, tick_y, w, 5 if len(series) == 2 else 8, color)
                text(left + w + 5, tick_y - 1, f"{value:,}", 8, INK)
    return drawing


def chart_image(block):
    try:
        from reportlab.graphics import renderSVG
    except ImportError:
        return None

    svg = renderSVG.drawToString(_chart(block))
    if isinstance(svg, str):
        svg = svg.encode("utf-8")
    return "data:image/svg+xml;base64," + base64.b64encode(svg).decode("ascii")


def render_pdf(document):
    from reportlab.graphics import renderPDF
    from reportlab.lib.colors import HexColor, white
    from reportlab.lib.enums import TA_RIGHT
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.platypus import Flowable, KeepTogether, LongTable, PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    import reportlab

    font_dir = Path(reportlab.__file__).with_name("fonts")
    for font, filename in (("ReportSans", "Vera.ttf"), ("ReportSansBold", "VeraBd.ttf")):
        if font not in pdfmetrics.getRegisteredFontNames():
            pdfmetrics.registerFont(TTFont(font, font_dir / filename))

    output = BytesIO()
    margin = 43
    pdf = SimpleDocTemplate(output, pagesize=A4, leftMargin=margin, rightMargin=margin, topMargin=56,
                            bottomMargin=43, title=document["title"], author="SocialBench AI")
    width = pdf.width - 12
    base = ParagraphStyle("ReportBody", fontName="ReportSans", fontSize=10.2, leading=15,
                          textColor=HexColor(INK), spaceAfter=6)
    cover_title = ParagraphStyle("CoverTitle", parent=base, fontName="ReportSansBold", fontSize=26, leading=33,
                                 spaceAfter=14)
    heading = ParagraphStyle("Section", parent=base, fontName="ReportSansBold", fontSize=17, leading=22,
                             spaceBefore=10, spaceAfter=6, keepWithNext=True)
    subheading = ParagraphStyle("Subheading", parent=base, fontName="ReportSansBold", fontSize=11.5, leading=15,
                                spaceBefore=6, spaceAfter=4, keepWithNext=True)
    small = ParagraphStyle("ReportSmall", parent=base, fontSize=8.5, leading=12, textColor=HexColor(MUTED), spaceAfter=5)
    cell = ParagraphStyle("Cell", parent=base, fontSize=9.2, leading=12.4, spaceAfter=0)
    number = ParagraphStyle("Number", parent=cell, alignment=TA_RIGHT)
    head = ParagraphStyle("Column", parent=cell, fontName="ReportSansBold", fontSize=9, textColor=HexColor(INDIGO))
    head_number = ParagraphStyle("ColumnNumber", parent=head, alignment=TA_RIGHT)
    kpi_number = ParagraphStyle("KPI", parent=base, fontName="ReportSansBold", fontSize=16, leading=20, spaceAfter=0)
    logo = ImageReader(str(Path(__file__).resolve().parent / "static" / "brand" / "icon.png"))

    def p(text, style=base):
        return Paragraph(escape(str(text)).replace("\n", "<br/>"), style)

    def page_header(canvas, doc):
        page_width, page_height = A4
        canvas.setStrokeColor(HexColor(BORDER))
        canvas.setLineWidth(.7)
        canvas.line(margin, page_height - 45, page_width - margin, page_height - 45)
        canvas.line(margin, 36, page_width - margin, 36)
        canvas.drawImage(logo, margin, page_height - 36, width=18, height=18, mask="auto")
        canvas.setFillColor(HexColor(INK))
        brand_text = canvas.beginText(margin + 25, page_height - 30)
        brand_text.setFont("ReportSans", 9)
        brand_text.textOut("SocialBench ")
        brand_text.setFillColor(HexColor(INDIGO))
        brand_text.textOut("AI")
        canvas.drawText(brand_text)
        canvas.setFillColor(HexColor(INK))
        canvas.setFont("ReportSans", 8.5)
        canvas.drawRightString(page_width - margin, page_height - 30, document["title"])
        canvas.setFillColor(HexColor(MUTED))
        canvas.drawString(margin, 23, document["period"])
        canvas.drawRightString(page_width - margin, 23, f"Page {doc.page}")

    class VectorChart(Flowable):
        def __init__(self, block):
            super().__init__()
            self.drawing = _chart(block, ("ReportSans", "ReportSansBold"))
            self.factor = min(1, width / self.drawing.width)
            self.width = self.drawing.width * self.factor
            self.height = self.drawing.height * self.factor

        def draw(self):
            self.canv.saveState()
            self.canv.scale(self.factor, self.factor)
            renderPDF.draw(self.drawing, self.canv, 0, 0)
            self.canv.restoreState()

    banner = Table([[p("SOCIAL MEDIA ANALYTICS  /  PERFORMANCE REPORT", small)],
                    [p(document["title"], cover_title)], [p(document["description"])]], colWidths=[width], hAlign="LEFT")
    banner.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), HexColor(LAVENDER)), ("LINEBEFORE", (0, 0), (0, -1), 3, HexColor(INDIGO)),
        ("LEFTPADDING", (0, 0), (-1, -1), 17), ("RIGHTPADDING", (0, 0), (-1, -1), 17),
        ("TOPPADDING", (0, 0), (-1, 0), 17), ("BOTTOMPADDING", (0, -1), (-1, -1), 16),
    ]))
    names = [_short_label(name, 90) for name in document["scope"][:6]]
    if len(document["scope"]) > len(names):
        names.append(f"+ {len(document['scope']) - len(names):,} more listed in the report")
    meta_rows = [
        ("Reporting period", document["period"]),
        ("Generated", document["generated"]),
        ("Platform scope", document["platform_label"]),
        ("Businesses included", "\n".join(names)),
    ]
    cover_meta = Table([[p(label, head), p(value, cell)] for label, value in meta_rows],
                       colWidths=[width * .28, width * .72], hAlign="LEFT")
    cover_meta.setStyle(TableStyle([
        ("LINEBELOW", (0, 0), (-1, -1), .5, HexColor(BORDER)), ("TOPPADDING", (0, 0), (-1, -1), 9),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 9), ("VALIGN", (0, 0), (-1, -1), "TOP"),
    ]))
    story = [Spacer(1, 42), banner, Spacer(1, 18), cover_meta]
    if len(document["sections"]) >= 5:
        story.extend([Spacer(1, 10), p("Contents", subheading)])
        story.extend(Paragraph(f'<link href="#{section["key"]}" color="{INDIGO}">{escape(section["title"])}</link>', small)
                     for section in document["sections"])
    story.append(PageBreak())

    for section in document["sections"]:
        story.append(Paragraph(f'<a name="{section["key"]}"/>{escape(section["title"])}', heading))
        for block in section["blocks"]:
            kind = block["kind"]
            if kind == "paragraph":
                story.append(p(block["text"]))
            elif kind == "metrics":
                kpis = Table([[ [p(label, small), p(value, kpi_number if len(value) < 11 else cell)]
                               for label, value in block["items"]]], colWidths=[width / 4] * 4, hAlign="LEFT")
                kpis.setStyle(TableStyle([
                    ("BACKGROUND", (0, 0), (-1, -1), HexColor("#F3F4FD")), ("INNERGRID", (0, 0), (-1, -1), 2, white),
                    ("TOPPADDING", (0, 0), (-1, -1), 9), ("BOTTOMPADDING", (0, 0), (-1, -1), 10),
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ]))
                story.extend([kpis, Spacer(1, 9)])
            elif kind == "notes":
                story.append(p(block["title"], subheading))
                story.extend(p(text) for text in block["items"])
            elif kind == "table":
                story.append(p(block["title"], subheading))
                weights = block["weights"] or [1.4] + [1] * (len(block["headers"]) - 1)
                columns = [width * weight / sum(weights) for weight in weights]
                header_cells = [p(label, head_number if i >= block["numeric_from"] else head)
                                for i, label in enumerate(block["headers"])]
                body = [[p(value, number if i >= block["numeric_from"] else cell) for i, value in enumerate(row)]
                        for row in block["rows"]]
                grid = LongTable([header_cells, *body], colWidths=columns, hAlign="LEFT", repeatRows=1,
                                 splitByRow=1, splitInRow=0)
                grid.setStyle(TableStyle([
                    ("BACKGROUND", (0, 0), (-1, 0), HexColor(LAVENDER)),
                    ("ROWBACKGROUNDS", (0, 1), (-1, -1), [white, HexColor("#F8F9FD")]),
                    ("LINEBELOW", (0, 0), (-1, 0), .6, HexColor(BORDER)),
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                    ("TOPPADDING", (0, 0), (-1, -1), 3), ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
                ]))
                story.extend([grid, Spacer(1, 4)])
            elif kind == "figure":
                chart = [p(block["title"], subheading), VectorChart(block)]
                if block["note"]:
                    chart.append(p(block["note"], small))
                story.append(KeepTogether(chart))
    pdf.build(story, onFirstPage=page_header, onLaterPages=page_header)
    output.seek(0)
    return output
