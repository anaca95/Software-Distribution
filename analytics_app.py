"""Painel público GA4. Render: gunicorn analytics_app:server --bind 0.0.0.0:$PORT --workers 1 --threads 4 --timeout 120"""
import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone

import plotly.graph_objects as go
from dash import Dash, Input, Output, dcc, html
from google.analytics.data_v1beta import BetaAnalyticsDataClient
from google.analytics.data_v1beta.types import (
    DateRange, Dimension, Filter, FilterExpression, Metric, OrderBy, RunReportRequest,
)
from google.oauth2 import service_account

# GA4_PROPERTY_ID é o ID numérico da propriedade, NÃO o Measurement ID G-X3WPEB9C1H.
PROPERTY_ID = os.getenv("GA4_PROPERTY_ID", "").strip()
EVENTS = {"demo_video_click": "Vídeos demo", "download_click": "Downloads",
          "whatsapp_click": "WhatsApp", "license_click": "Licenças"}
SCOPES = ["https://www.googleapis.com/auth/analytics.readonly"]
CACHE_SECONDS = 300
_cache = {}
_lock = threading.Lock()
logger = logging.getLogger(__name__)


def make_client():
    # Secret env JSON ou GOOGLE_APPLICATION_CREDENTIALS apontando para Secret File.
    secret = os.getenv("GA4_CREDENTIALS_JSON")
    if secret:
        credentials = service_account.Credentials.from_service_account_info(
            json.loads(secret), scopes=SCOPES)
        return BetaAnalyticsDataClient(credentials=credentials)
    return BetaAnalyticsDataClient()  # Application Default Credentials; nunca no HTML.


def fetch_data(days):
    if not re.fullmatch(r"[0-9]+", PROPERTY_ID):
        raise ValueError("GA4_PROPERTY_ID ausente ou inválido")
    client = make_client()
    # Dias completos, no fuso da propriedade, evitam comparar hoje parcial com dias completos.
    def report(metrics, dimensions=(), **kwargs):
        return client.run_report(request=RunReportRequest(
            property=f"properties/{PROPERTY_ID}",
            date_ranges=[DateRange(start_date=f"{days}daysAgo", end_date="yesterday")],
            metrics=[Metric(name=m) for m in metrics],
            dimensions=[Dimension(name=d) for d in dimensions], **kwargs),
            timeout=15, retry=None)

    totals = report(["totalUsers", "screenPageViews"])
    daily = report(["totalUsers"], ["date"], limit=90,
                   order_bys=[OrderBy(dimension=OrderBy.DimensionOrderBy(dimension_name="date"))])
    events = report(["eventCount"], ["eventName"], limit=4,
                    dimension_filter=FilterExpression(filter=Filter(
                        field_name="eventName", in_list_filter=Filter.InListFilter(
                            values=list(EVENTS), case_sensitive=True))))
    sources = report(["sessions"], ["sessionSourceMedium"], limit=10,
                     order_bys=[OrderBy(metric=OrderBy.MetricOrderBy(metric_name="sessions"), desc=True)])
    timezone_name = totals.metadata.time_zone or "UTC"
    from zoneinfo import ZoneInfo
    end = datetime.now(ZoneInfo(timezone_name)).date() - timedelta(days=1)
    dates = [end - timedelta(days=i) for i in reversed(range(days))]
    by_date = {r.dimension_values[0].value: int(r.metric_values[0].value) for r in daily.rows}
    return {
        "totals": [int(v.value) for v in totals.rows[0].metric_values] if totals.rows else [0, 0],
        "dates": [d.isoformat() for d in dates],
        "users": [by_date.get(d.strftime("%Y%m%d"), 0) for d in dates],
        "events": {r.dimension_values[0].value: int(r.metric_values[0].value) for r in events.rows},
        "sources": [(r.dimension_values[0].value, int(r.metric_values[0].value)) for r in sources.rows],
        "fetched": datetime.now(timezone.utc).strftime("%d/%m/%Y %H:%M UTC"),
        "timezone": timezone_name,
        "thresholded": any(r.metadata.subject_to_thresholding for r in (totals, daily, events, sources)),
    }


def get_data(days):
    # Cache compartilhado pelas threads; também limita tentativas durante falhas da API.
    with _lock:
        entry = _cache.get(days)
        now = time.monotonic()
        if entry and now < entry["expires"]:
            return entry["data"], entry["failed"]
        try:
            data, failed = fetch_data(days), False
        except Exception as exc:
            logger.warning("Consulta GA4 indisponível (%s)", type(exc).__name__)
            # Detalhe da resposta de permissão apenas nos logs privados do servidor.
            # Não registra JSON de credenciais, tokens ou cabeçalhos da requisição.
            from google.api_core.exceptions import PermissionDenied
            if isinstance(exc, PermissionDenied):
                detail = str(exc.message).replace("\n", " ").replace("\r", " ")[:2000]
                logger.warning("GA4 PermissionDenied: %s", detail)
            data, failed = (entry["data"] if entry else None), True
        _cache[days] = {"data": data, "failed": failed, "expires": time.monotonic() + CACHE_SECONDS}
        return data, failed


def figure(title, trace=None, message=None):
    fig = go.Figure(data=[trace] if trace is not None else [])
    fig.update_layout(title=title, template="plotly_white", paper_bgcolor="#ffffff",
                      plot_bgcolor="#ffffff", font={"family": "Segoe UI, Arial, sans-serif", "size": 14, "color": "#172033"},
                      colorway=["#2563eb", "#1d4ed8", "#64748b"],
                      hoverlabel={"bgcolor": "#ffffff", "font_color": "#172033", "bordercolor": "#dbe3ec"},
                      margin={"l": 55, "r": 25, "t": 65, "b": 60}, height=360)
    fig.update_xaxes(gridcolor="#edf1f5", zerolinecolor="#dbe3ec", automargin=True)
    fig.update_yaxes(gridcolor="#edf1f5", zerolinecolor="#dbe3ec", automargin=True)
    if message:
        fig.add_annotation(text=message, x=.5, y=.5, xref="paper", yref="paper", showarrow=False)
    return fig


def card(label, value):
    return html.Div([html.P(label), html.Strong(value)], className="metric")


app = Dash(__name__, title="Stray Cats | Live Analytics", update_title="Atualizando…")
server = app.server
app.index_string = '''<!DOCTYPE html>
<html lang="pt-BR"><head>{%metas%}<title>{%title%}</title>{%favicon%}{%css%}
<style>
:root {
    color-scheme: light;
    --background: #f4f7fb;
    --surface: #ffffff;
    --primary: #2563eb;
    --primary-dark: #1d4ed8;
    --primary-soft: #dbeafe;
    --text-main: #172033;
    --text-secondary: #64748b;
    --border: #dbe3ec;
    --shadow-sm: 0 4px 12px rgba(15, 23, 42, 0.06);
    --radius-md: 14px;
}
* { box-sizing: border-box; }
body {
    margin: 0;
    background: var(--background);
    color: var(--text-main);
    font: 16px "Segoe UI", Arial, sans-serif;
    line-height: 1.6;
}
.shell { max-width: 1180px; margin: auto; padding: 40px 20px; }
h1 {
    color: #0f172a;
    font-size: clamp(32px, 4vw, 46px);
    line-height: 1.15;
    letter-spacing: -1.4px;
    margin: 14px 0 20px;
}
p { line-height: 1.7; color: var(--text-secondary); }
.brand { color: var(--primary); font-weight: 800; font-size: 14px; letter-spacing: 2px; }
.metrics {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
    gap: 14px;
    margin: 24px 0;
}
.metric {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: var(--radius-md);
    box-shadow: var(--shadow-sm);
    padding: 22px;
    min-width: 0;
}
.metric p { margin: 0 0 12px; }
.metric strong { color: var(--primary); font-size: 1.9rem; overflow-wrap: anywhere; }
.charts {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(min(100%, 420px), 1fr));
    gap: 20px;
}
.chart {
    min-width: 0;
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: var(--radius-md);
    box-shadow: var(--shadow-sm);
    overflow: hidden;
    margin-bottom: 20px;
}
label { font-weight: 650; }
#status { min-height: 3em; font-size: 14px; }
#period .Select-control {
    background: var(--surface);
    border-color: var(--border);
    border-radius: 8px;
    min-height: 46px;
}
#period .Select-value-label, #period .Select-placeholder { color: var(--text-main); }
#period .Select-menu-outer {
    background: var(--surface);
    color: var(--text-main);
    border-color: var(--border);
}
#period .VirtualizedSelectFocusedOption { background: var(--primary-soft); }
#period .is-focused > .Select-control {
    border-color: var(--primary);
    box-shadow: 0 0 0 3px rgba(37, 99, 235, .16);
}
@media (max-width: 720px) {
    .shell { padding: 28px 14px; }
    .metrics { gap: 10px; grid-template-columns: repeat(2, minmax(0, 1fr)); }
    .metric { padding: 16px; }
}
@media (max-width: 350px) { .metrics { grid-template-columns: 1fr; } }
</style></head><body>{%app_entry%}<footer>{%config%}{%scripts%}{%renderer%}</footer></body></html>'''
app.layout = html.Main([
    html.Div("STRAY CATS SOFTWARE", className="brand"),
    html.H1("Live Analytics"),
    html.P("Dados reais do próprio website, explorados com Python, Plotly e Dash."),
    html.P("Relatórios de dias completos até ontem. Atualização a cada 5 minutos; "
           "os dados estão sujeitos ao processamento do Google Analytics, sem atualização instantânea."),
    html.Label("Período", htmlFor="period"),
    dcc.Dropdown(id="period", options=[{"label": f"Últimos {d} dias completos", "value": d}
                                      for d in (7, 30, 90)], value=30, clearable=False,
                 searchable=False, style={"maxWidth": "340px", "color": "#172033", "marginTop": "10px"}),
    html.P(id="status", role="status"),
    dcc.Loading(html.Div([
        html.Div(id="metrics", className="metrics"),
        dcc.Graph(id="daily", className="chart", config={"displaylogo": False}),
        html.Div([dcc.Graph(id="events", className="chart", config={"displaylogo": False}),
                  dcc.Graph(id="sources", className="chart", config={"displaylogo": False})], className="charts"),
    ]), color="#2563eb"),
    html.P("Usuários são distintos no período; a soma dos usuários diários pode ser maior. "
           "Visualizações podem incluir visitas repetidas. Eventos medem cliques, não compras. "
           "Origem representa sessões por origem/mídia (10 principais). "
           "Um evento ausente pode não ter ocorrido, não ter sido coletado ou ter sido limitado pelo GA4."),
    dcc.Interval(id="refresh", interval=CACHE_SECONDS * 1000, n_intervals=0),
], className="shell")


@app.callback(Output("metrics", "children"), Output("daily", "figure"),
              Output("events", "figure"), Output("sources", "figure"),
              Output("status", "children"), Input("period", "value"), Input("refresh", "n_intervals"))
def update_dashboard(days, _tick):
    days = days if type(days) is int and days in (7, 30, 90) else 30
    data, failed = get_data(days)
    titles = ("Usuários por dia", "Interações por tipo de evento", "Origem do tráfego · sessões")
    if data is None:
        status = ("Painel aguardando configuração do GA4." if not re.fullmatch(r"[0-9]+", PROPERTY_ID)
                  else "Dados temporariamente indisponíveis. Uma nova tentativa ocorrerá automaticamente.")
        return ([card(label, "—") for label in ["Usuários", "Visualizações", *EVENTS.values()]],
                *[figure(t, message="Sem dados disponíveis") for t in titles], status)
    fmt = lambda n: f"{n:,}".replace(",", ".")
    cards = [card("Usuários", fmt(data["totals"][0])), card("Visualizações", fmt(data["totals"][1]))]
    cards += [card(label, fmt(data["events"][key]) if key in data["events"] else "—")
              for key, label in EVENTS.items()]
    daily = figure(titles[0], go.Scatter(x=data["dates"], y=data["users"], mode="lines+markers",
                                       line={"color": "#2563eb"}, name="Usuários"))
    daily.update_yaxes(rangemode="tozero", dtick=1 if max(data["users"], default=0) < 10 else None)
    counts = data["events"]
    events = figure(titles[1], go.Bar(x=[EVENTS[k] for k in counts], y=list(counts.values()),
                                    marker_color="#2563eb"),
                    "Nenhum evento retornado no período" if not counts else None)
    rows = list(reversed(data["sources"]))
    sources = figure(titles[2], go.Bar(y=[r[0] for r in rows], x=[r[1] for r in rows],
                                      orientation="h", marker_color="#1d4ed8"),
                     "Nenhuma sessão retornada no período" if not rows else None)
    sources.update_yaxes(automargin=True)
    status = f"Consulta: {data['fetched']} · Fuso da propriedade: {data['timezone']}."
    if failed:
        status += " Atualização indisponível; exibindo a última consulta bem-sucedida."
    if data["thresholded"]:
        status += " O GA4 aplicou limites de privacidade aos resultados."
    return cards, daily, events, sources, status


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "8050")), debug=False)
