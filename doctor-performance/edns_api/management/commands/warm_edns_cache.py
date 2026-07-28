"""Pre-compute every heavy projection for the latest CalculationRun into the shared cache.

Cold, the heavy aggregates run 0.5-30s each (/ask/query alone was ~30s) against a 60s client
timeout -- whoever opens the app first pays that cost, and when a call loses the race the UI
silently swaps in synthetic data. Warm they are single-digit milliseconds. Run this after a
recompute (and on container start) so no real user ever hits a cold key.

    python manage.py warm_edns_cache
    python manage.py warm_edns_cache --as-of run_daily_2026-07-25_065534
"""
import json
import time

from django.core.management.base import BaseCommand

from edns_engine.models import CalculationRun


class Command(BaseCommand):
    help = "Warm the EDNS projection cache for the latest (or a given) computation run."

    def add_arguments(self, parser):
        parser.add_argument("--as-of", dest="as_of", default=None,
                            help="run_id to warm. Defaults to the latest completed run.")
        parser.add_argument("--quiet", action="store_true", help="Only print the summary line.")
        parser.add_argument("--no-http", dest="http", action="store_false", default=True,
                            help="Skip the whole-response (HTTP) warm phase.")
        parser.add_argument("--depth", choices=("inventory", "full"), default="inventory",
                            help="'inventory' warms the endpoint surface with representative ids "
                                 "(fast). 'full' additionally warms every specialty, doctor, payer "
                                 "and process answer/drill -- slower, but then nothing is ever cold.")

    def handle(self, *args, **options):
        # Imported lazily so `manage.py help` doesn't pay for the view module's imports.
        from edns_api import views

        as_of = options["as_of"]
        if as_of:
            try:
                run = CalculationRun.objects.get(run_id=as_of)
            except CalculationRun.DoesNotExist:
                self.stderr.write(self.style.ERROR(f"No computation run with run_id={as_of!r}."))
                return
            service = views.projection_service_for_run(run)
        else:
            from edns_engine.demo_pipeline import DemoProjectionService
            run = DemoProjectionService.latest_run()
            if not run:
                self.stderr.write(self.style.WARNING("No completed computation run -- nothing to warm."))
                return
            service = views.projection_service_for_run(run)

        if not options["quiet"]:
            self.stdout.write(f">>> Warming EDNS projection cache for run {run.run_id}")

        def warm(name, compute, *key_parts):
            t0 = time.time()
            try:
                views.cached_projection(name, run, compute, *key_parts)
                ok, note = True, ""
            except Exception as exc:
                ok, note = False, f"{type(exc).__name__}: {exc}"
            ms = int((time.time() - t0) * 1000)
            if not options["quiet"]:
                label = ":".join([name] + [str(p) for p in key_parts if p is not None])
                mark = self.style.SUCCESS("ok  ") if ok else self.style.ERROR("FAIL")
                self.stdout.write(f"    {mark} {ms:>6}ms  {label}" + (f"  -- {note}" if note else ""))
            return ok

        started = time.time()
        results = []

        # --- app chrome + control centre -------------------------------------------------
        # Every reporting basis the header control can send. The cache key includes the period, so
        # warming only the default would leave three of four selections cold.
        PERIODS = ("weekly", "monthly", "quarterly", "calendar")

        results.append(warm("command-bar-stats", service.command_bar_stats))
        for p in PERIODS:
            results.append(warm("objectives-kpis", lambda p=p: service.objectives_kpis(page=1, page_size=50, period=p), 1, 50, p))
        results.append(warm("target-cascade", service.target_cascade))
        results.append(warm("kpi-library", service.kpi_library))
        results.append(warm("process-capability", service.process_capability))
        results.append(warm("process-groups", service.process_groups))
        results.append(warm("quality-summary", service.quality_summary))
        results.append(warm("process-flow", lambda: service.process_flow(scope="module", scope_id=None), "module", None))
        try:
            views.cached_control_summary()
        except Exception:
            pass

        # --- Module 1 --------------------------------------------------------------------
        results.append(warm("m1-executive-summary", service.module1_executive_summary))
        results.append(warm("m1-specialties", service.module1_specialties))
        results.append(warm("m1-doctors", lambda: service.module1_doctors(page=1, page_size=25), 1, 25))
        for scope in ("specialty", "doctor", "payer"):
            results.append(warm("kpi-summaries", lambda s=scope: service.kpi_summaries(s, page=1, page_size=50), scope, 1, 50))
        for metric in ("fill", "noshow", "revenue"):
            results.append(warm("m1-heatmap", lambda m=metric: service.module1_heatmap(metric=m), metric, None, None, None))
            # The heatmap's "Explain" button, for each metric. The UI sends no context on that
            # click, so "none" is the key the view computes for it.
            results.append(warm("heatmap-explain", lambda m=metric: service.answer_heatmap_explain(m, ""), metric, "none"))
        results.append(warm("m1-no-show-risk", service.slots_no_show_risk))
        results.append(warm("m1-slot-actions", service.slots_recommended_actions))
        results.append(warm("m1-rooms", service.module1_rooms))
        results.append(warm("m1-payout", service.module1_payout))
        results.append(warm("m1-rca", service.module1_rca))

        # --- Module 2 (the slowest surface) ----------------------------------------------
        for p in PERIODS:
            results.append(warm("m2-executive", lambda p=p: service.module2_executive(period=p), p))
            results.append(warm("m2-kpis", lambda p=p: service.module2_kpis(period=p), p))
        results.append(warm("m2-payers", service.module2_payers))
        results.append(warm("m2-ageing", service.module2_ageing))
        results.append(warm("m2-funnel", service.module2_funnel))
        results.append(warm("m2-denials", service.module2_denials))
        results.append(warm("m2-collection", lambda: service.module2_collection(page=1, page_size=25), 1, 25))
        try:
            funnel = service.module2_funnel()  # already cached by the m2-funnel warm above
            for node in funnel.get("nodes") or []:
                key = node.get("key")
                if key:
                    results.append(warm("m2-funnel-accounts",
                                        lambda k=key: service.module2_funnel_stage_accounts(k, page=1, page_size=25),
                                        key, 1, 25))
        except Exception as exc:
            self.stderr.write(self.style.WARNING(f"    funnel stage warm skipped: {exc}"))

        # --- KPI detail drawers (the 6 Module-2 exec KPIs open these directly) -----------
        try:
            for item in (service.module2_kpis().get("items") or []):
                uid = item.get("uid")
                if uid:
                    results.append(warm("kpi-detail", lambda u=uid: service.kpi_detail(u), uid))
        except Exception as exc:
            self.stderr.write(self.style.WARNING(f"    m2 kpi-detail warm skipped: {exc}"))

        # --- drill roots + the four M1 lenses --------------------------------------------
        for lens in ("overview", "slot", "room", "payout"):
            results.append(warm("drill", lambda l=lens: service.drill_cards("specialty", lens=l),
                                "specialty", None, None, lens))
        results.append(warm("drill", lambda: service.drill_cards("payortype", lens="overview"),
                            "payortype", None, None, "overview"))

        # --- the M2 credit drawer + one level down each drill chain ----------------------
        results.append(warm("entity-answer", lambda: service.answer_for("credit", "m2"), "credit", "m2"))
        try:
            specialties = service.module1_specialties().get("items") or []
            if specialties:
                sp_id = specialties[0]["id"]
                results.append(warm("drill", lambda: service.drill_cards("doctor", parent_kind="specialty", parent_id=sp_id, lens="overview"),
                                    "doctor", "specialty", sp_id, "overview"))
            payortypes = service.drill_cards("payortype", lens="overview")
            for card in payortypes[:4]:
                ref = card.get("refId")
                if ref:
                    results.append(warm("drill", lambda r=ref: service.drill_cards("company", parent_kind="payortype", parent_id=r, lens="overview"),
                                        "company", "payortype", ref, "overview"))
        except Exception as exc:
            self.stderr.write(self.style.WARNING(f"    drill chain warm skipped: {exc}"))

        # --- report row builders (the binary download itself is not cacheable, but the row
        #     aggregation behind it is the slow part) --------------------------------------
        try:
            for module in ("m1", "m2"):
                for tpl in (service.reports_list(module=module).get("reports") or []):
                    rid = tpl["id"]
                    results.append(warm("report-rows", lambda r=rid: service.report_rows(r), rid))
        except Exception as exc:
            self.stderr.write(self.style.WARNING(f"    report row warm skipped: {exc}"))

        # --- Ask EDNS: suggestions + every pre-built health-card answer ------------------
        results.append(warm("ask-suggestions", service.ask_suggestions))
        for answer_id in ("kpis", "sla", "risk", "value"):
            results.append(warm("ask-answer", lambda a=answer_id: service.ask_answer_by_id(a), answer_id))
        try:
            for q in (service.ask_suggestions().get("items") or service.ask_suggestions().get("suggestions") or [])[:6]:
                question = q if isinstance(q, str) else (q.get("q") or q.get("question") or q.get("label"))
                if question:
                    results.append(warm("ask-query", lambda t=question: service.ask_query(t), question.strip().lower()))
        except Exception as exc:
            self.stderr.write(self.style.WARNING(f"    ask-query warm skipped: {exc}"))

        # --- phase 2: warm the WHOLE-RESPONSE cache over real HTTP ----------------------
        # Phase 1 warms the projection layer, which only helps views that were hand-wrapped in
        # cached_projection(). The response-cache middleware keys on the full request, so the first
        # click on a specific doctor / payer / patient / drill parent, and every binary report
        # download, was still cold. Replaying the real request surface through the middleware fixes
        # that for every route uniformly.
        if options["http"]:
            http_ok, http_total, http_ms = self._warm_http(service, run, options)
            self.stdout.write(self.style.SUCCESS(
                f">>> Response cache: warmed {http_ok}/{http_total} requests in {http_ms / 1000:.1f}s"
            ))
            results.extend([True] * http_ok + [False] * (http_total - http_ok))

        elapsed = time.time() - started
        ok_n = sum(1 for r in results if r)
        style = self.style.SUCCESS if ok_n == len(results) else self.style.WARNING
        self.stdout.write(style(
            f">>> Warmed {ok_n}/{len(results)} projections for {run.run_id} in {elapsed:.1f}s"
        ))

    # ------------------------------------------------------------------------------------
    # Phase 2 -- whole-response warm
    # ------------------------------------------------------------------------------------

    def _warm_http(self, service, run, options):
        """Replay the read surface through the real middleware stack so the response cache is hot.

        Uses DRF's APIClient, which runs the full middleware chain, so entries land under exactly
        the keys a browser request will compute. Only reads are replayed -- nothing here creates an
        action, acknowledges a notification or writes a preference.
        """
        import time as _time

        from django.conf import settings as dj_settings
        from django.contrib.auth import get_user_model
        from rest_framework.test import APIClient

        if "testserver" not in dj_settings.ALLOWED_HOSTS:
            dj_settings.ALLOWED_HOSTS.append("testserver")
        user = get_user_model().objects.filter(is_superuser=True).first() or get_user_model().objects.first()
        client = APIClient()
        client.force_authenticate(user=user)

        requests = self._request_inventory(service, options["depth"])
        ok = 0
        started = _time.time()
        for method, path, body in requests:
            try:
                response = client.post(path, data=body or {}, format="json") if method == "POST" else client.get(path)
                if 200 <= response.status_code < 300:
                    ok += 1
                elif not options["quiet"]:
                    self.stdout.write(self.style.WARNING(f"    {response.status_code} {method} {path}"))
            except Exception as exc:
                if not options["quiet"]:
                    self.stdout.write(self.style.ERROR(f"    ERR {method} {path} -- {type(exc).__name__}: {exc}"))
        return ok, len(requests), int((_time.time() - started) * 1000)

    def _request_inventory(self, service, depth):
        """Every read request worth pre-warming, as (method, path, body) tuples."""
        from urllib.parse import quote

        def enc(value):
            return quote(str(value), safe="")

        reqs = [
            ("GET", "/api/v1/bootstrap", None), ("GET", "/api/v1/me", None),
            ("GET", "/api/v1/health/", None), ("GET", "/api/v1/architecture/", None),
            ("GET", "/api/v1/platform/status", None),
            ("GET", "/api/v1/command-bar/stats", None),
            ("GET", "/api/v1/command-bar/stats?module=m1", None),
            ("GET", "/api/v1/command-bar/stats?module=m2", None),
            ("GET", "/api/v1/notifications", None),
            ("GET", "/api/v1/control-centre/summary", None),
            ("GET", "/api/v1/control-centre/groups", None),
            ("GET", "/api/v1/control-centre/journey", None),
            ("GET", "/api/v1/objectives/cascade", None),
            ("GET", "/api/v1/me/preferences/control-centre", None),
            ("GET", "/api/v1/kpis/library", None),
            ("GET", "/api/v1/process-capability", None),
            ("GET", "/api/v1/process-explorer/groups", None),
            ("GET", "/api/v1/quality/summary", None),
            ("GET", "/api/v1/ask/suggestions", None),
            ("GET", "/api/v1/module1/meta", None), ("GET", "/api/v1/module2/meta", None),
            ("GET", "/api/v1/module1/executive-summary", None),
            ("GET", "/api/v1/module1/specialties", None),
            ("GET", "/api/v1/module1/slots", None),
            ("GET", "/api/v1/module1/slots/no-show-risk", None),
            ("GET", "/api/v1/module1/slots/recommended-actions", None),
            ("GET", "/api/v1/module1/rooms", None),
            ("GET", "/api/v1/module1/payout", None),
            ("GET", "/api/v1/module1/rca", None),
            ("GET", "/api/v1/module2/payers", None),
            ("GET", "/api/v1/module2/ageing", None),
            ("GET", "/api/v1/module2/funnel", None),
            ("GET", "/api/v1/module2/denials", None),
            ("GET", "/api/v1/module2/collection", None),
            ("GET", "/api/v1/process-flow?scope=module", None),
            ("GET", "/api/v1/reports/templates", None),
            ("POST", "/api/v1/ask/query", {"question": "Why is DSO above target?"}),
        ]
        for period in ("weekly", "monthly", "quarterly", "calendar"):
            reqs.append(("GET", f"/api/v1/objectives/kpis?period={period}", None))
            reqs.append(("GET", f"/api/v1/module2/kpis?period={period}", None))
            reqs.append(("GET", f"/api/v1/module2/executive?period={period}", None))
        reqs += [("GET", "/api/v1/objectives/kpis", None), ("GET", "/api/v1/module2/kpis", None),
                 ("GET", "/api/v1/module2/executive", None)]
        for answer_id in ("kpis", "sla", "risk", "value"):
            reqs.append(("GET", f"/api/v1/ask/answers/{answer_id}", None))
        for metric in ("fill", "noshow", "revenue"):
            reqs.append(("GET", f"/api/v1/module1/heatmap?metric={metric}", None))
            reqs.append(("POST", "/api/v1/answers/heatmap-explain", {"metric": metric, "context": {}}))
        for lens in ("overview", "slot", "room", "payout"):
            reqs.append(("GET", f"/api/v1/drill/specialty?lens={lens}", None))
        reqs.append(("GET", "/api/v1/drill/specialty", None))
        reqs.append(("GET", "/api/v1/drill/payortype", None))
        reqs.append(("GET", "/api/v1/answers/entity/credit/m2", None))

        # Paginated lists: warm the first few pages, which is what a user actually scrolls.
        for page in (1, 2, 3):
            reqs.append(("GET", f"/api/v1/module1/doctors?page={page}&pageSize=25", None))
            reqs.append(("GET", f"/api/v1/process-explorer/processes?page={page}&pageSize=25", None))
        for scope in ("specialty", "doctor", "payer"):
            reqs.append(("GET", f"/api/v1/module1/{'specialties' if scope == 'specialty' else 'doctors'}/kpis", None))
        reqs.append(("GET", "/api/v1/module1/specialties/kpis", None))
        reqs.append(("GET", "/api/v1/module1/doctors/kpis", None))

        # Reports: list + every format of every report (the binary bytes cache too).
        report_ids = []
        for module in ("m1", "m2"):
            reqs.append(("GET", f"/api/v1/reports?module={module}", None))
            try:
                report_ids += [r["id"] for r in (service.reports_list(module=module).get("reports") or [])]
            except Exception:
                pass
        for report_id in report_ids:
            for fmt in ("csv", "xlsx", "pdf"):
                reqs.append(("GET", f"/api/v1/reports/{report_id}/download?format={fmt}", None))

        # Funnel stage worklists.
        try:
            for node in (service.module2_funnel().get("nodes") or []):
                if node.get("key"):
                    reqs.append(("GET", f"/api/v1/module2/funnel/{node['key']}/accounts?page=1&pageSize=25", None))
        except Exception:
            pass

        # Objective KPI detail drawers (clicked from the Control-Centre objectives grid).
        try:
            for item in (service.objectives_kpis(page=1, page_size=50).get("items") or []):
                if item.get("uid"):
                    reqs.append(("GET", f"/api/v1/objectives/kpis/{enc(item['uid'])}", None))
                    reqs.append(("GET", f"/api/v1/kpis/{enc(item['uid'])}", None))
        except Exception:
            pass

        # Module 2 KPI drawers.
        try:
            for item in (service.module2_kpis().get("items") or []):
                if item.get("uid"):
                    reqs.append(("GET", f"/api/v1/kpis/{enc(item['uid'])}", None))
        except Exception:
            pass

        specialties = []
        doctors = []
        payers = []
        try:
            specialties = [s["id"] for s in (service.module1_specialties().get("items") or [])]
        except Exception:
            pass
        try:
            doctors = [d["id"] for d in (service.module1_doctors(page=1, page_size=25).get("items") or [])]
        except Exception:
            pass
        try:
            payers = [p["refId"] for p in service.drill_cards("payortype", lens="overview") if p.get("refId")]
        except Exception:
            pass

        limit = None if depth == "full" else 5
        for specialty_id in specialties:
            reqs.append(("GET", f"/api/v1/module1/specialties/{enc(specialty_id)}/answer", None))
            reqs.append(("GET", f"/api/v1/answers/entity/specialty/{enc(specialty_id)}", None))
            reqs.append(("GET", f"/api/v1/drill/doctor?parentKind=specialty&parentId={enc(specialty_id)}", None))
        for doctor_id in doctors[:limit]:
            reqs.append(("GET", f"/api/v1/module1/doctors/{enc(doctor_id)}", None))
            reqs.append(("GET", f"/api/v1/module1/doctors/{enc(doctor_id)}/answer", None))
            reqs.append(("GET", f"/api/v1/answers/entity/doctor/{enc(doctor_id)}", None))
            reqs.append(("GET", f"/api/v1/module1/doctors/{enc(doctor_id)}/payers", None))
            reqs.append(("GET", f"/api/v1/drill/payer?parentKind=doctor&parentId={enc(doctor_id)}", None))
            reqs.append(("GET", f"/api/v1/process-flow?scope=doctor&scopeId={enc(doctor_id)}", None))
        for payer_type in payers:
            reqs.append(("GET", f"/api/v1/answers/entity/payortype/{enc(payer_type)}", None))
            reqs.append(("GET", f"/api/v1/drill/company?parentKind=payortype&parentId={enc(payer_type)}", None))

        # Payer-level drilldowns: patient cards, patient lists and the payer answer. These were the
        # last consistently-cold clicks -- a payer parent is not derivable from the payortype list.
        payer_codes = []
        try:
            from edns_canonical.models import Payer
            payer_codes = list(Payer.objects.values_list("code", flat=True))
        except Exception:
            pass
        # All 17 payers, not just the first `limit`: the payer-parent patient drill is the single
        # slowest call on the surface (~5s cold) and PAY005 sat outside a 5-item slice, so the one
        # endpoint most worth warming was the one being skipped. 16 specialties are cheap likewise.
        for payer_code in payer_codes:
            reqs.append(("GET", f"/api/v1/answers/entity/payer/{enc(payer_code)}", None))
            reqs.append(("GET", f"/api/v1/drill/patient?parentKind=payer&parentId={enc(payer_code)}", None))
            reqs.append(("GET", f"/api/v1/drill/doctor?parentKind=company&parentId={enc(payer_code)}", None))
        for doctor_id in doctors[:limit]:
            for payer_code in payer_codes[:2]:
                reqs.append(("GET", f"/api/v1/module1/doctors/{enc(doctor_id)}/payers/{enc(payer_code)}/answer", None))
                reqs.append(("GET", f"/api/v1/module1/doctors/{enc(doctor_id)}/payers/{enc(payer_code)}/patients", None))

        # Processes: the explorer's own answer route per process.
        try:
            process_names = [p["name"] for p in (service.process_groups().get("items") and [] or [])]
        except Exception:
            process_names = []
        try:
            process_names = [p["name"] for p in (service.process_explorer_processes().get("items") or [])] if hasattr(service, "process_explorer_processes") else process_names
        except Exception:
            pass
        for name in process_names[:limit]:
            reqs.append(("GET", f"/api/v1/process-explorer/processes/{quote(name)}/answer", None))
            reqs.append(("GET", f"/api/v1/answers/entity/process/{quote(name)}", None))

        # De-duplicate while preserving order; bodies make the tuple hashable via JSON.
        seen, unique = set(), []
        for method, path, body in reqs:
            marker = (method, path, json.dumps(body, sort_keys=True) if body else "")
            if marker in seen:
                continue
            seen.add(marker)
            unique.append((method, path, body))
        return unique
