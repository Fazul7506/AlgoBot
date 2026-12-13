from django.test import SimpleTestCase, TestCase
from unittest.mock import patch
from django.contrib.auth import get_user_model
from django.urls import reverse
from apps.core.models import UserProfile


class BillingTerminalUiContractTests(SimpleTestCase):
    def test_billing_dashboard_reference_is_responsive_and_keeps_live_data_contracts(self):
        from pathlib import Path
        template = Path("apps/core/templates/core/billing.html").read_text(encoding="utf-8")
        for marker in (
            "Billing &amp; Payments", "billing-summary-grid", "billing-plan-grid",
            "billing-payment-table", "billing-usage-grid", "billing-account-status",
            'id="billing-checkout-form"', "{% csrf_token %}",
            'data-provider="pesapal"', 'data-provider="intasend"', 'data-provider="paypal"',
            "data-cancel-subscription", "data-billing-refresh",
            "billing-security-list", "billing-tabs",
            "@media(max-width:1200px)", "@media(max-width:850px)",
            "@media(max-width:580px)", "@media(max-width:360px)",
            "@media(max-width:680px)", "grid-template-columns:18px minmax(0,1fr) minmax(0,40%)",
            "Usage is measured from persisted platform activity/database records",
            "renderPlans(catalog,activePlan,String(plansSnapshot?.provider||'intasend').toLowerCase(),plansSnapshot?.providers||{})",
        ):
            with self.subTest(marker=marker):
                self.assertIn(marker, template)
        self.assertIn("billing-summary-grid{display:grid;grid-template-columns:repeat(4", template)
        self.assertIn("billing-usage-track", template)
        self.assertIn("billing-tabs a", template)
        self.assertNotIn("Visa •••• 4242", template)
        self.assertNotIn("$49.00", template)


    def test_theme_preference_boots_and_loads_on_pages_without_a_theme_toggle(self):
        from pathlib import Path
        shell = Path("static/js/base_shell.js").read_text(encoding="utf-8")
        self.assertIn("if(button?.dataset.themeBound==='true')return;", shell)
        self.assertIn("if(button)button.addEventListener('click',async()=>", shell)
        self.assertIn("Load account preferences on every authenticated page", shell)
        self.assertIn("document.body.dataset.authenticated==='true'&&!document.documentElement.dataset.accountPreferencesLoaded", shell)
        self.assertNotIn("if(!button||button.dataset.themeBound==='true')return;", shell)

    def test_billing_template_keeps_enterprise_visible_and_quota_source_transparent(self):
        from pathlib import Path
        template = Path("apps/core/templates/core/billing.html").read_text(encoding="utf-8")
        self.assertIn("ENTERPRISE", template)
        self.assertIn("currency='USD'", template)
        self.assertIn("!Number.isFinite(raw)?0:raw", template)
        self.assertIn("Usage is measured from persisted platform activity/database records", template)
        self.assertNotIn("filter(p=>p.plan!=='ENTERPRISE'||admin)", template)
        self.assertNotIn("Contact sales", template)
        self.assertIn("support@algobot.dpdns.org", template)
        self.assertNotIn("support@algobot.com", template)
        self.assertIn("PLAN_FEATURES", template)
        self.assertIn("Not included", template)
        self.assertIn("billing-plan-features", template)
        self.assertIn('data-provider="pesapal"', template)
        self.assertIn('data-provider="intasend"', template)
        self.assertIn("renderPlans(catalog,activePlan,String(plansSnapshot?.provider||'intasend').toLowerCase(),plansSnapshot?.providers||{})", template)
        self.assertIn('data-provider=\"pesapal\"', template)
        self.assertIn("billing-provider-logo pesapal-logo", template)
        self.assertIn('data-provider=\"intasend\"', template)
        self.assertIn("billing-provider-logo intasend-logo", template)
        self.assertIn('data-provider=\"paypal\"', template)
        self.assertIn("paypal-mark-color.svg", template)
        self.assertIn("PayPal unavailable", template)
        self.assertNotIn("Pay with IntaSend", template)
        self.assertNotIn("Pay with Pesapal", template)
        self.assertIn('Included with every account', template)
        self.assertIn('Checkout unavailable', template)
        self.assertNotIn("name==='FREE'?'Use Free':'Choose plan'", template)

    def test_payment_provider_controls_show_provider_names_and_keep_accessible_labels(self):
        from pathlib import Path
        template = Path("apps/core/templates/core/billing.html").read_text(encoding="utf-8")
        self.assertIn("icons/payments/pesapal.svg", template)
        self.assertIn("EW5SO1YUyLv7luuQQdXwh1wLKa4.svg", template)
        self.assertIn("paypal-mark-color.svg", template)
        self.assertIn('aria-label="Continue with Pesapal', template)
        self.assertIn('aria-label="Continue with IntaSend', template)
        self.assertIn('class="billing-provider-label">Continue with Pesapal</span>', template)
        self.assertIn('class="billing-provider-label">Continue with IntaSend</span>', template)
        self.assertIn('class="billing-provider-label">Continue with PayPal</span>', template)
        self.assertIn('class="billing-provider-label">PayPal unavailable</span>', template)
        self.assertIn(".billing-provider-button .billing-provider-label{display:inline!important", template)
        self.assertNotIn(".billing-provider-button span{display:none}", template)

    def test_billing_uses_algobot_theme_tokens_and_single_column_mobile_plan_cards(self):
        from pathlib import Path
        template = Path("apps/core/templates/core/billing.html").read_text(encoding="utf-8")
        for token in ("var(--accent", "var(--panel", "var(--panel2", "var(--text", "var(--muted", "var(--line"):
            self.assertIn(token, template)
        self.assertIn("@media(max-width:850px)", template)
        self.assertIn("grid-template-columns:minmax(0,1fr)!important", template)
        self.assertIn("word-break:normal", template)
        self.assertIn("overflow-wrap:break-word", template)
        self.assertIn(".billing-side-heading h2", template)
        self.assertIn(".usage-card", template)
        self.assertIn(".billing-status-completed", template)
        self.assertIn(".billing-intasend-security .intasend-trust-badge img", template)

    def test_theme_account_preference_load_does_not_overwrite_a_newer_user_toggle(self):
        from pathlib import Path
        shell = Path("static/js/base_shell.js").read_text(encoding="utf-8")
        self.assertIn("let themeInteractionVersion=0;", shell)
        self.assertIn("themeInteractionVersion+=1;", shell)
        self.assertIn("const preferenceLoadVersion=themeInteractionVersion;", shell)
        self.assertIn("if(themeInteractionVersion===preferenceLoadVersion)", shell)
        self.assertIn("applyPreferences(prefs);", shell)
        self.assertIn("applyPreferences({...prefs,theme:validThemes.has(latest)?latest:document.documentElement.dataset.theme});", shell)
        self.assertIn("validThemes.has(prefs.theme)?prefs.theme", shell)

    def test_global_error_bus_does_not_toast_background_read_failures(self):
        from pathlib import Path
        client = Path("static/js/core/api_client.js").read_text(encoding="utf-8")
        shell = Path("static/js/base_shell.js").read_text(encoding="utf-8")
        self.assertIn("Background/polling GET failures are rendered by their owning page state", client)
        self.assertIn("error?.code === 'API_TIMEOUT'", client)
        self.assertIn("error?.code === 'NETWORK_ERROR'", client)
        self.assertIn("API_ERROR_DEDUPE_MS = 30000", shell)

    def test_intasend_badge_is_limited_to_intasend_billing_surfaces(self):
        from pathlib import Path

        badge_include = '{% include "core/partials/intasend_trust_badge.html" %}'
        self.assertIn(badge_include, Path("apps/core/templates/core/billing.html").read_text(encoding="utf-8"))
        success = Path("apps/core/templates/core/billing_success.html").read_text(encoding="utf-8")
        self.assertIn('{% if provider == "intasend" %}' + badge_include + "{% endif %}", success)
        self.assertNotIn(badge_include, Path("apps/core/templates/core/billing_cancel.html").read_text(encoding="utf-8"))

    def test_billing_backend_catalogue_includes_enterprise_without_ui_role_filtering(self):
        from pathlib import Path
        billing = Path("apps/core/views_billing.py").read_text(encoding="utf-8")
        self.assertIn('"ENTERPRISE": _safe_price(getattr(settings, "ALGOBOT_ENTERPRISE_PRICE_CENTS", None))', billing)
        self.assertIn('\"paypal\": service.paypal_is_configured()', billing)
        self.assertIn('\"paypal_prices\":', billing)
        template = Path("apps/core/templates/core/billing.html").read_text(encoding="utf-8")
        self.assertNotIn("p.plan!=='ENTERPRISE'||admin", template)
        self.assertNotIn("if(name==='ENTERPRISE')", template)
        self.assertIn('data-checkout-plan="${esc(name)}"', template)

    def test_billing_checkout_is_csrf_protected_post_not_get_navigation(self):
        from pathlib import Path
        template = Path("apps/core/templates/core/billing.html").read_text(encoding="utf-8")
        self.assertIn('id="billing-checkout-form"', template)
        self.assertIn('method="post"', template)
        self.assertIn("{% csrf_token %}", template)
        self.assertIn("checkoutForm.requestSubmit()", template)
        self.assertNotIn("/billing/checkout/start/?plan=", template)

    def test_terminal_template_uses_canonical_shell_navigation(self):
        from pathlib import Path
        template = Path("apps/core/templates/core/trading.html").read_text(encoding="utf-8")
        self.assertIn('data-page="trading-terminal"', template)
        self.assertIn('data-api-root="/api/"', template)
        shell = Path("static/js/base_shell.js").read_text(encoding="utf-8")
        self.assertIn("syncActiveNavigation", shell)
        self.assertNotIn("frontend_shell.js", str(Path("apps/core/templates/base.html").read_text(encoding="utf-8")))

    def test_shared_api_client_is_the_mutation_owner(self):
        from pathlib import Path
        client = Path("static/js/core/api_client.js").read_text(encoding="utf-8")
        self.assertIn("credentials: options.credentials || 'include'", client)
        self.assertIn("window.AlgoBotAPI", client)
        self.assertNotIn("bootstrappedCsrfToken", client)
        self.assertNotIn("X-CSRFToken", client)
        self.assertNotIn("X-Algobot-Account-ID", client)

    def test_terminal_account_switch_uses_canonical_api_client(self):
        from pathlib import Path
        terminal = Path("static/js/trading_terminal.js").read_text(encoding="utf-8")
        self.assertIn("const canonicalApi=(u,o={},t=10000)=>window.AlgoBotFrontendData.request(u,o,t);", terminal)
        self.assertIn("window.AlgoBotServices?.request?.('trading'", terminal)
        self.assertIn("switchAuthoritativeAccount", terminal)
        self.assertIn("window.AlgoBotAccountContext.selectAccount(id)", terminal)
        self.assertNotIn("/api/brokers/accounts/${encodeURIComponent(id)}/select/", terminal)
        self.assertNotIn("same-origin", terminal)
        self.assertNotIn("X-CSRFToken", terminal)

    def test_terminal_mutations_do_not_force_session_cookies_without_csrf(self):
        from pathlib import Path
        terminal = Path("static/js/trading_terminal.js").read_text(encoding="utf-8")
        self.assertIn("const api=(u,o={},t=10000)=>{const options={...o};", terminal)
        self.assertNotIn("const options={credentials:'include',...o}", terminal)
        # The shared data contract sends the authenticated session only to
        # server-account-scoped workspace routes, while bearer tokens remain
        # the API authentication authority for preview/order/AI mutations.
        client = Path("static/js/core/frontend_data_contract.js").read_text(encoding="utf-8")
        self.assertIn("credentials:sessionAccountContext?'include':'omit'", client)
        self.assertIn("headers.set('Authorization','Bearer '+accessToken)", client)
        self.assertIn("protectedPublicPaths.test(path)", client)
        self.assertIn("(?:market|signals|strategies|analysis|risk|deriv|trade-history|user-modules)", client)

    def test_shared_service_runtime_never_sends_account_override_header(self):
        from pathlib import Path
        runtime = Path("static/js/core/service_runtime.js").read_text(encoding="utf-8")
        self.assertNotIn("X-Algobot-Account-ID", runtime)

    def test_account_context_never_lets_stale_local_storage_override_server_state(self):
        from pathlib import Path
        context = Path("static/js/core/account_context.js").read_text(encoding="utf-8")
        self.assertIn("/api/brokers/accounts/active/", context)
        self.assertNotIn("is_preferred", context)
        self.assertNotIn("is_default", context)
        self.assertNotIn("(storedId&&rows.find(a=>accountId(a)===storedId))", context)
        self.assertIn("const target=(serverId&&rows.find(a=>accountId(a)===serverId))||serverSelected||", context)
        self.assertIn("rows.find(a=>a.is_active===true)||null", context)
        self.assertNotIn("rows.find(a=>a.status==='active'&&a.credential_status==='ready')", context)
        self.assertIn("clearTransientState", context)
        self.assertNotIn("X-Algobot-Account-ID", context)
        self.assertNotIn("rememberedId", context)
        self.assertIn("function getSelectedId(){return accountId(getSelected())||null}", context)

    def test_sidebar_and_terminal_ai_use_canonical_account_context(self):
        from pathlib import Path
        sidebar = Path("static/js/sidebar_account_switch.js").read_text(encoding="utf-8")
        ai = Path("static/js/trading_terminal_ai.js").read_text(encoding="utf-8")
        self.assertIn("window.AlgoBotAccountContext", sidebar)
        self.assertIn("await context().selectAccount(id)", sidebar)
        self.assertNotIn("api(`/api/brokers/accounts/${encodeURIComponent(id)}/select/`", sidebar)
        self.assertIn("window.AlgoBotServices?.request?.('ai'", ai)
        self.assertIn("const selectedAccount=()=>window.AlgoBotAccountContext?.getSelected?.()||null;", ai)
        self.assertIn("notifyOnError:false", ai)

    def test_live_broker_ui_does_not_register_a_second_account_selection_handler(self):
        from pathlib import Path
        live_ui = Path("static/js/live_broker_ui.js").read_text(encoding="utf-8")
        self.assertIn("Sidebar account presentation and switching are owned by", live_ui)
        self.assertNotIn("switchButton.onclick = () => selectAccount", live_ui)
        self.assertNotIn("request(`/api/brokers/accounts/${target.id}/select/", live_ui)
        self.assertIn("context.selectAccount(id)", live_ui)

    def test_frontend_transport_uses_bearer_auth_with_scoped_session_csrf(self):
        from pathlib import Path
        client = Path("static/js/core/frontend_data_contract.js").read_text(encoding="utf-8")
        self.assertIn("browserApiTokenUrl", client)
        self.assertIn("window.location.origin+'/api/auth/browser-token/'", client)
        self.assertNotIn("browserApiTokenUrl=()=>apiBase", client)
        self.assertIn("/api/auth/browser-token/", client)
        self.assertIn("ensureApiAccessToken", client)
        self.assertIn("headers.set('Authorization'", client)
        self.assertIn("credentials:sessionAccountContext?'include':'omit'", client)
        self.assertNotIn("ensureCsrfCookie", client)
        self.assertIn("isSessionAccountSelectUrl", client)
        self.assertIn("isSessionAccountContextUrl", client)
        self.assertIn("protectedPublicPaths.test(path)", client)
        self.assertIn("(?:market|signals|strategies|analysis|risk|deriv|trade-history|user-modules)", client)
        self.assertIn("ensureApiAccessToken", client)
        self.assertIn("headers.set('Authorization'", client)
        self.assertIn("credentials:sessionAccountContext?'include':'omit'", client)
        self.assertNotIn("readCsrfToken", client)
        self.assertNotIn("headers.set('X-CSRFToken',csrfToken)", client)
        self.assertNotIn("X-Algobot-Account-ID", client)
        self.assertNotIn("/api/csrf/", client)

    def test_frontend_data_contract_cache_buster_matches_bearer_transport(self):
        from pathlib import Path
        template = Path("apps/core/templates/base.html").read_text(encoding="utf-8")
        client = Path("static/js/core/frontend_data_contract.js").read_text(encoding="utf-8")
        self.assertIn("ensureApiAccessToken", client)
        self.assertIn("{% static 'js/core/frontend_data_contract.js' %}?v=20261106-session-origin-bootstrap1", template)
        self.assertNotIn("{% static 'js/core/frontend_data_contract.js' %}?v=20260929-bearerauth2", template)
        self.assertNotIn("{% static 'js/core/frontend_data_contract.js' %}?v=20260913-sameorigin1", template)

    def test_frontend_transport_allows_only_idempotent_account_switch_fallback(self):
        from pathlib import Path
        client = Path("static/js/core/frontend_data_contract.js").read_text(encoding="utf-8")
        self.assertIn("sameOriginRetryPath", client)
        self.assertIn("forceSameOrigin=false", client)
        self.assertIn("window.location.origin", client)
        self.assertIn("Execution", client)

    def test_active_broker_websocket_scopes_events_to_the_http_session_account(self):
        from pathlib import Path
        consumer = Path("apps/core/broker_events.py").read_text(encoding="utf-8")
        portfolio = Path("apps/core/broker_resource_consumers.py").read_text(encoding="utf-8")
        routing = Path("deriv_platform/routing.py").read_text(encoding="utf-8")
        positions = Path("static/js/positions.js").read_text(encoding="utf-8")
        self.assertIn("get_active_account_for_session", consumer)
        self.assertIn('self.scope.get("session")', consumer)
        self.assertIn("account_event_matches_active_account", consumer)
        self.assertIn("_broker_connection_accepted = True", consumer)
        self.assertIn("get_active_account_for_session", portfolio)
        self.assertIn('self.scope.get("session")', portfolio)
        self.assertIn('if not getattr(self, "_broker_connection_accepted", False):', portfolio)
        self.assertIn('path("ws/broker/", BrokerEventConsumer.as_asgi())', routing)
        self.assertIn("function reconnect()", positions)
        self.assertIn("window.AlgoBotBrokerState?.subscribe?.", positions)
        self.assertIn("state.accountId=accountId();", positions)
        self.assertNotIn("account.switch", positions)

    def test_ai_predictions_workspace_uses_authenticated_bearer_transport_for_post(self):
        from pathlib import Path
        client = Path("static/js/predictions_workspace_fix.js").read_text(encoding="utf-8")
        self.assertIn("window.AlgoBotFrontendData?.request", client)
        self.assertIn("request('/api/ai/predict/'", client)
        self.assertIn("timeout=12000", client, "AI workspace GETs must have a bounded timeout so the page cannot remain loading indefinitely.")
        self.assertNotIn("/api/ai/training-jobs/", client, "Staff-only AI governance endpoints must not be polled by the user-facing predictions page.")
        self.assertIn("const [models, preds] = await Promise.allSettled([", client)
        self.assertIn("Staff only", client, "The page must not misrepresent staff-only training job data as a user-accessible metric.")
        self.assertIn("new MutationObserver(() => cleanupLegacy())", client, "Legacy shell scripts must not reintroduce duplicate page headings.")
        predictions_template = Path("apps/core/templates/core/predictions.html").read_text(encoding="utf-8")
        self.assertIn("js/deriv_market_asset_manifest.js", predictions_template)
        self.assertIn("js/market_asset_registry.js", predictions_template)
        self.assertIn("js/predictions_workspace_fix.js", predictions_template)
        self.assertNotIn("data-chart-zoom-range", client)
        self.assertNotIn("Chart zoom controls", client)
        self.assertIn("window.AlgoBotServices?.instruments?.list", client, "Predictions must use the shared instrument service backed by the Terminal catalogue.")
        self.assertNotIn("getJSON('/api/market/catalogue/'", client, "Predictions must not bypass the shared instrument service.")
        self.assertNotIn("/api/market/broker-catalogue/", client, "Predictions must not call the legacy catalogue alias.")
        self.assertNotIn("data-ai-market-list", client, "AI Predictions must not render a second custom instrument list beside the global anchored dropdown.")
        self.assertNotIn("data-ai-market-symbol", client, "The global anchored dropdown is the only instrument selection control.")
        self.assertIn("window.AlgoBotAnchoredSelects?.refresh?.(select)", client, "Catalogue updates must refresh the single anchored dropdown.")
        self.assertIn("bind(root); try{await load(root);}", client, "Instrument catalogue loading must start independently of AI model/history requests.")
        self.assertIn("select.dataset.aiCatalogueLoading === 'true'", client, "Repeated catalogue triggers must be coalesced.")
        self.assertIn("const d = await catalogue({ timeout: 7000 });", client, "The prediction selector must use the shared instrument service with a bounded transport timeout.")
        self.assertNotIn("const boundedJSON", client, "Catalogue timeout must abort through the shared API transport, not leave an orphaned request.")
        self.assertNotIn("/api/market/symbols/", client, "Predictions must not fall back to a duplicate instrument API.")
        self.assertIn("Retry instrument list", client)
        self.assertIn("data-ai-selected-icon", client, "Selected prediction must show its verified instrument SVG beside its name.")
        self.assertIn("ai-insight-market-icon", client, "Every insight instrument label must carry its resolved market SVG or an explicit unmapped fallback.")
        self.assertIn("algobot-ai-predictions-card-parity", client, "Selected prediction and insights cards must share responsive card styling.")
        self.assertIn("data-ai-catalogue-status", client, "Instrument catalogue failures must be visible with a retry path rather than leave a loading message indefinitely.")
        self.assertNotIn("credentials:'same-origin'", client)
        self.assertNotIn("X-CSRFToken", client)
        self.assertNotIn("document.cookie.match", client)

    def test_analysis_bootstraps_markets_and_shared_picker_hides_symbols(self):
        from pathlib import Path
        analysis = Path("static/js/analysis_workspace.js").read_text(encoding="utf-8")
        analysis_css = Path("static/css/analysis_reference_redesign.css").read_text(encoding="utf-8")
        analysis_template = Path("apps/core/templates/core/analysis.html").read_text(encoding="utf-8")
        shared_picker = Path("static/js/market_picker_enhancement.js").read_text(encoding="utf-8")
        base = Path("apps/core/templates/base.html").read_text(encoding="utf-8")
        api = Path("apps/analysis/views.py").read_text(encoding="utf-8")
        self.assertNotIn('analysis-markets-data', analysis_template, "Analysis must not bootstrap a second server-rendered instrument catalogue.")
        self.assertIn('id="symbol"', analysis_template)
        self.assertNotIn('analysisMarketIcon', analysis_template, "Analysis must not render a second selected-instrument icon beside the anchored dropdown.")
        self.assertIn('marketOverviewRows', analysis)
        self.assertIn('analysis-market-cell', analysis)
        self.assertIn('hasModelEvidence', analysis)
        self.assertIn('const signalText=hasModelEvidence?', analysis)
        self.assertIn('predictionDirection=hasModelEvidence?', analysis)
        self.assertIn('sessionStorage.setItem(cacheKey(symbol,tf,limit)', analysis)
        self.assertIn('request(path, options={}, timeout=15000)', analysis)
        self.assertIn('refreshAccount:false,refreshMarket:true', analysis, "Analysis market refresh must not force a slow account synchronization.")
        self.assertNotIn('refreshAccount:true,refreshMarket:true', analysis)
        self.assertIn('timeout=1.5))', api, "Supplementary live quote lookup must not hold the Analysis response open.")
        self.assertIn('markets({forceRefresh:true})', analysis, "The Analysis refresh control must retry an empty market catalogue.")
        service_facade = Path("static/js/core/algobot_services.js").read_text(encoding="utf-8")
        self.assertIn("const url = '/api/market/catalogue/' + (forceRefresh ? '?refresh=1' : '');", service_facade, "The shared instrument service must translate forceRefresh into the canonical catalogue refresh query.")
        self.assertIn('Instruments unavailable — retry', analysis, "An empty catalogue must provide a visible recovery action rather than a dead-end message.")
        self.assertIn("direction: ltr !important", analysis_css, "Analysis must neutralize inherited RTL layout direction.")
        self.assertIn("text-align: left !important", analysis_css, "Analysis must restore normal left-aligned content.")
        self.assertIn("grid-template-columns: minmax(0, 1fr) !important", analysis_css, "Analysis root must not collapse into a narrow inherited grid column.")
        self.assertIn(".app-content {\n  display: block !important;", analysis_css, "Analysis must use the full app-content column rather than a constrained shared grid track.")
        self.assertIn("20261104-anchored-only1", analysis_template, "The shell-width stylesheet fix must bypass stale browser caches.")
        self.assertIn('sync_active_symbols()', api, "The backend must repopulate an empty catalogue from the authoritative Deriv feed.")
        self.assertIn('MARKET_CATALOGUE_UNAVAILABLE', api, "Catalogue failures must return an explicit diagnostic code.")
        self.assertIn("window.AlgoBotServices?.instruments?.list", analysis, "Analysis must use the shared connected-broker instrument service.")
        self.assertNotIn("/api/market/catalogue/", analysis, "Analysis must not duplicate the canonical endpoint URL outside the shared service facade.")
        self.assertNotIn("/analysis/markets/", analysis, "Analysis must not call its duplicate catalogue endpoint.")
        market_watch = Path("static/js/market_watch.js").read_text(encoding="utf-8")
        trade_history = Path("static/js/trade_history.js").read_text(encoding="utf-8")
        terminal = Path("static/js/trading_terminal.js").read_text(encoding="utf-8")
        self.assertIn("window.AlgoBotServices?.instruments?.list", market_watch, "Market Watch must use the shared connected-broker instrument service.")
        self.assertNotIn("/api/market/catalogue/", market_watch, "Market Watch must not duplicate the canonical catalogue URL outside the shared service facade.")
        self.assertIn("window.AlgoBotServices.instruments.list", trade_history, "Trade History must load its market filter through the shared instrument service.")
        self.assertNotIn("/api/market/catalogue/", trade_history, "Trade History must not duplicate the canonical catalogue endpoint.")
        self.assertIn("window.AlgoBotServices.request('trade-history'", trade_history, "Trade History records must use the shared authenticated service transport.")
        self.assertIn("window.AlgoBotServices.instruments.list", terminal, "Trading Terminal must load instruments through the shared service.")
        self.assertNotIn("/api/market/catalogue/", terminal, "Trading Terminal must not duplicate the canonical catalogue endpoint.")
        backtesting = Path("static/js/backtesting_workspace_fix.js").read_text(encoding="utf-8")
        strategy_builder = Path("static/js/strategy_builder.js").read_text(encoding="utf-8")
        live_broker = Path("static/js/live_broker_ui.js").read_text(encoding="utf-8")
        self.assertIn("window.AlgoBotServices?.instruments?.list", backtesting, "Backtesting must use the shared connected-broker instrument service.")
        self.assertNotIn("/api/market/catalogue/", backtesting, "Backtesting must not duplicate the canonical catalogue endpoint outside the shared service facade.")
        self.assertNotIn("/api/market/broker-catalogue/", backtesting)
        self.assertIn("window.AlgoBotServices?.instruments?.list", strategy_builder, "Strategy Builder must use the shared connected-broker instrument service.")
        self.assertNotIn("/api/market/catalogue/", strategy_builder, "Strategy Builder must not duplicate the canonical catalogue endpoint outside the shared service facade.")
        self.assertNotIn("/api/market/broker-catalogue/", strategy_builder)
        self.assertIn("window.AlgoBotServices?.instruments?.list", live_broker, "Live Broker UI must use the shared connected-broker instrument service.")
        self.assertNotIn("/api/market/catalogue/", live_broker, "Live Broker UI must not duplicate the canonical catalogue endpoint outside the shared service facade.")
        self.assertNotIn("/api/markets/symbols/", live_broker)
        enterprise = Path("static/js/enterprise_templates.js").read_text(encoding="utf-8")
        self.assertIn("/api/market/catalogue/", enterprise)
        self.assertNotIn("/api/market/symbols/", enterprise)
        self.assertIn("window.AlgoBotServices?.instruments?.list", analysis, "Analysis must use the shared connected-broker instrument service.")
        self.assertNotIn("/api/market/catalogue/", analysis, "Analysis must not duplicate the canonical endpoint URL outside the shared service facade.")
        self.assertNotIn("/analysis/markets/", analysis, "Analysis must not call its duplicate catalogue endpoint.")
        market_watch = Path("static/js/market_watch.js").read_text(encoding="utf-8")
        trade_history = Path("static/js/trade_history.js").read_text(encoding="utf-8")
        terminal = Path("static/js/trading_terminal.js").read_text(encoding="utf-8")
        self.assertIn("window.AlgoBotServices?.instruments?.list", market_watch)
        self.assertIn("window.AlgoBotServices.instruments.list", trade_history)
        self.assertNotIn("/api/market/catalogue/", trade_history)
        self.assertIn("window.AlgoBotServices.instruments.list", terminal)
        self.assertNotIn("/api/market/catalogue/", terminal)
        self.assertIn('market_picker_enhancement.js', base)
        self.assertIn('market_asset_registry.js', base)
        self.assertIn('option.textContent = name', shared_picker)
        self.assertIn('AlgoBotMarketAssets?.renderIcon', shared_picker)
        self.assertIn('ANALYSIS_CONTRACT_TIMEOUT_SECONDS', api)
        self.assertIn('trading remains blocked', api)

    def test_market_labels_hide_tickers_across_user_facing_workspaces(self):
        from pathlib import Path
        checks = {
            "static/js/market_scanner.js": ["esc(marketDisplayName)", "scanner-market-unmapped"],
            "static/js/predictions_workspace_fix.js": ["chartMarketName", "marketDisplayName(rawSymbol"],
            "static/js/trading_terminal.js": ["marketDisplayName(r)", "PRE-TRADE ESTIMATE"],
            "static/js/trade_history.js": ["loadMarketCatalogue", "marketIcon(row)"],
            "static/js/positions.js": ["Market", "AlgoBotMarketPicker?.marketName"],
            "static/js/trade_history.js": ["AlgoBotMarketPicker?.marketName"],
            "static/js/signals_workspace_rebuild.js": ["window.AlgoBotMarketAssets?.renderIcon?.(row)", "data-open-signal"],
            "static/js/orders.js": ["AlgoBotMarketPicker?.marketName"],
            "static/js/risk.js": ["AlgoBotMarketPicker?.marketName"],
            "static/js/backtesting_workspace_fix.js": ["['symbol','Market']", "Market / timeframe"],
            "static/js/data_center.js": ["AlgoBotMarketPicker?.marketName"],
            "static/js/strategy_builder.js": ["<span>Market</span>"],
            "static/js/strategy_center_fix.js": ["AlgoBotMarketPicker?.marketName"],
            "static/js/dashboard_command_center.js": ["const marketName = item"],
        }
        for filename, markers in checks.items():
            source = Path(filename).read_text(encoding="utf-8")
            for marker in markers:
                with self.subTest(filename=filename, marker=marker):
                    self.assertIn(marker, source)
        picker = Path("static/js/market_picker_enhancement.js").read_text(encoding="utf-8")
        self.assertIn('select[name="symbol"]', picker)
        self.assertIn('select[data-ai-symbol]', picker)
        self.assertIn('select[data-symbol]', picker)
        self.assertNotIn('market-picker-icon', picker, "The label normalizer must not create a second selector wrapper or selected-icon renderer.")
        self.assertIn('global anchored-select', picker)
        self.assertIn('const marketIcon = item', picker)
        self.assertIn('const enhanceDisplay = node', picker)
        self.assertIn('select[data-history-symbol]', picker)
        history_template = Path("apps/core/templates/core/trade_history.html").read_text(encoding="utf-8")
        self.assertIn('Market<select data-history-symbol>', history_template)

    def test_server_rendered_market_attribution_uses_display_names(self):
        from pathlib import Path
        portfolio_views = Path("apps/core/views_portfolio_v2.py").read_text(encoding="utf-8")
        performance_template = Path("apps/core/templates/core/performance_center.html").read_text(encoding="utf-8")
        postmortem_template = Path("apps/core/templates/core/trade_postmortems.html").read_text(encoding="utf-8")
        self.assertIn('row["display_name"] = market_names.get', portfolio_views)
        self.assertIn('trade.display_name = market_names.get', portfolio_views)
        self.assertIn('{{ trade.display_name|default:trade.symbol|default:"Market instrument" }}', performance_template)
        self.assertIn('{{ t.display_name|default:"Market instrument" }}', postmortem_template)
        self.assertNotIn('>{{ row.symbol }}<', performance_template)
        self.assertNotIn('>{{ t.symbol }}<', postmortem_template)

    def test_api_client_does_not_monkey_patch_global_fetch_and_has_safe_advisory_fallbacks(self):
        from pathlib import Path
        client = Path("static/js/core/api_client.js").read_text(encoding="utf-8")
        self.assertIn("sameOriginFallbackPath", client)
        self.assertIn("/api/ai/predict/", client)
        self.assertIn("accounts", client)
        self.assertIn("select", client)
        self.assertNotIn("window.fetch = guardedFetch", client)


class TerminalLegacyTransportContractTests(SimpleTestCase):
    def test_live_broker_ui_uses_canonical_frontend_transport(self):
        from pathlib import Path
        client = Path("static/js/live_broker_ui.js").read_text(encoding="utf-8")
        self.assertIn("AlgoBotFrontendData?.request", client)
        self.assertNotIn("fetch(url, {credentials:'same-origin'", client)
        self.assertNotIn("X-CSRFToken", client)
        self.assertNotIn("csrftoken=", client)
        template = Path("apps/core/templates/base.html").read_text(encoding="utf-8")
        self.assertIn("{% static 'js/live_broker_ui.js' %}?v=20261116-usd-active-account-repair2", template)
        self.assertNotIn("{% static 'js/live_broker_ui.js' %}?v=20260827-logoutmodal1", template)

@patch("apps.core.broker_onboarding.has_authorized_broker_connection", new=lambda user, request=None: True)
@patch("apps.core.broker_onboarding.has_verified_account_email", new=lambda user, request=None: True)
@patch("apps.core.permissions.has_authorized_broker_connection", new=lambda user, request=None: True)
@patch("apps.core.permissions.has_verified_account_email", new=lambda user, request=None: True)
@patch("apps.core.broker_onboarding.has_authorized_broker_connection", new=lambda user, request=None: True)
@patch("apps.core.broker_onboarding.has_verified_account_email", new=lambda user, request=None: True)
class TerminalRuntimeBoundaryTests(TestCase):
    def test_authenticated_terminal_loads_without_csrf_cookie_bootstrap(self):
        user_model = get_user_model()
        user = user_model.objects.create_user(username="terminal-bearer-test", email="terminal-bearer@example.test", password="test-password")
        UserProfile.objects.update_or_create(user=user, defaults={"email_verified": True})
        self.client.force_login(user)

        response = self.client.get(reverse("trading_page"))

        self.assertEqual(response.status_code, 200)
        self.assertNotIn("/api/csrf/", response.content.decode("utf-8"))
        self.assertNotIn("ensure_csrf_cookie", response.content.decode("utf-8"))

    def test_authenticated_browser_api_token_issues_short_lived_jwt(self):
        user_model = get_user_model()
        user = user_model.objects.create_user(username="terminal-token-test", email="terminal-token@example.test", password="test-password")
        UserProfile.objects.update_or_create(user=user, defaults={"email_verified": True})
        self.client.force_login(user)

        response = self.client.get(reverse("browser_api_token"))

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json().get("access"))
        self.assertGreater(response.json().get("expires_in", 0), 0)

    def test_terminal_bearer_token_authenticates_protected_api_without_csrf(self):
        user_model = get_user_model()
        user = user_model.objects.create_user(username="terminal-bearer-api-test", email="terminal-bearer-api@example.test", password="test-password")
        UserProfile.objects.update_or_create(user=user, defaults={"email_verified": True})
        self.client.force_login(user)

        token_response = self.client.get(reverse("browser_api_token"))
        token = token_response.json()["access"]

        response = self.client.get(
            "/api/brokers/accounts/",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )

        self.assertEqual(response.status_code, 200)
        self.assertNotIn("csrftoken", response.cookies)


class TerminalAiTimeframeContractTests(SimpleTestCase):
    def test_terminal_ai_uses_chart_timeframe_instead_of_hardcoded_m1(self):
        from pathlib import Path
        ai = Path("static/js/trading_terminal_ai.js").read_text(encoding="utf-8")
        self.assertIn("selectedTimeframe='M1'", ai)
        self.assertIn("algobot:chart-timeframe-changed", ai)
        self.assertIn("timeframe:selectedTimeframe", ai)
        self.assertNotIn("timeframe:'M1'", ai)

    def test_chart_publishes_selected_timeframe_to_terminal_consumers(self):
        from pathlib import Path
        chart = Path("static/js/deriv_pro_chart.js").read_text(encoding="utf-8")
        self.assertIn("algobot:chart-timeframe-changed", chart)
        self.assertIn("seconds:state.tf", chart)
        self.assertIn("label:b.textContent.trim()", chart)

    def test_ai_candle_lookup_reconciles_model_and_canonical_market_timeframes(self):
        from pathlib import Path
        views = Path("apps/ai_engine/views.py").read_text(encoding="utf-8")
        self.assertIn("candle_timeframe", views)
        self.assertIn("raw_timeframe.upper()", views)
        self.assertIn("amount}{unit.lower()}", views)
        self.assertIn('r"([SMHD])(\\d+)"', views)
        self.assertIn("timeframe=candle_timeframe", views)


class TerminalBrokerReadinessContractTests(SimpleTestCase):
    def test_terminal_requires_authoritative_connection_and_credentials_before_execution(self):
        from pathlib import Path
        terminal = Path("static/js/trading_terminal.js").read_text(encoding="utf-8")
        self.assertIn("selectedAccount()?.connection_eligible===true", terminal)
        self.assertIn("a.selection_eligible!==true", terminal)
        self.assertIn("a.connection_eligible!==true", terminal)
        self.assertIn("if(!brokerReady())throw new Error(brokerReadinessReason())", terminal)
        self.assertIn("if(!brokerReady()){result(", terminal)
        self.assertIn("syncExecutionControls", terminal)


    def test_terminal_manual_direction_is_bound_to_selected_broker_contract(self):
        from pathlib import Path
        terminal = Path("static/js/trading_terminal.js").read_text(encoding="utf-8")
        self.assertIn("window.__algobotPreparedManualDirection", terminal)
        self.assertIn("String(b.dataset.direction||'').toUpperCase()===prepared", terminal)
        self.assertIn("contract_type:contract,direction:orderDirection.toLowerCase()", terminal)
        broker_contracts = Path("static/js/broker_native_market.js").read_text(encoding="utf-8")
        self.assertIn("DIGITDIFF|DIGITODD", broker_contracts)

    def test_terminal_clears_live_quote_values_when_stream_is_not_live(self):
        from pathlib import Path
        watchdog = Path("static/js/terminal_market_watchdog.js").read_text(encoding="utf-8")
        self.assertIn("if (state !== 'live')", watchdog)
        self.assertIn("data-q=\"ask\"", watchdog)
        self.assertIn("Unavailable", watchdog)

    def test_terminal_does_not_cache_stale_market_or_contract_catalogues_as_fresh(self):
        from pathlib import Path
        terminal = Path("static/js/trading_terminal.js").read_text(encoding="utf-8")
        contracts = Path("static/js/broker_native_market.js").read_text(encoding="utf-8")
        self.assertIn("p?.stale!==true", terminal)
        self.assertIn("if(!stale)writeCapabilitiesCache(normalized,payload)", contracts)
        self.assertIn("Using stale broker contract metadata", contracts)

    def test_terminal_orders_are_account_scoped_and_uncertain_execution_is_locked(self):
        from pathlib import Path
        terminal = Path("static/js/trading_terminal.js").read_text(encoding="utf-8")
        reconcile = Path("static/js/terminal_phase2.js").read_text(encoding="utf-8")
        self.assertIn("account_scope=active", terminal)
        self.assertIn("const canonicalApi=(u,o={},t=10000)=>window.AlgoBotFrontendData.request(u,o,t);", terminal)
        self.assertIn("const api=(u,o={},t=10000)=>{const options={...o};", terminal)
        self.assertIn("account_scope=active", reconcile)
        self.assertIn("credentials:'include'", reconcile)
        self.assertIn("executionUncertain", terminal)
        self.assertIn("const uncertain=previewPassed&&", terminal)
        self.assertIn("remains locked until broker state is reconciled", terminal)
        self.assertNotIn("executed by Deriv", terminal)
        self.assertNotIn("is_preferred", terminal)
        self.assertNotIn("accounts[0]?.id", terminal)

    def test_terminal_ai_discards_results_for_changed_account_market_or_timeframe(self):
        from pathlib import Path
        ai = Path("static/js/trading_terminal_ai.js").read_text(encoding="utf-8")
        template = Path("apps/core/templates/core/trading.html").read_text(encoding="utf-8")
        self.assertIn("const context={symbol,accountId:String(account.id),timeframe:selectedTimeframe}", ai)
        self.assertIn("String(currentAccount?.id||'')!==context.accountId", ai)
        self.assertIn("selectedTimeframe!==context.timeframe", ai)
        self.assertIn("function scheduleAnalyse(){clearTimeout(scheduled);resetForSymbol();", ai)
        self.assertIn("v=20261017-csrf-transport1", template)

    def test_terminal_preview_displays_broker_estimate_and_submits_duration(self):
        from pathlib import Path
        terminal = Path("static/js/trading_terminal.js").read_text(encoding="utf-8")
        template = Path("apps/core/templates/core/trading.html").read_text(encoding="utf-8")
        self.assertIn('name="duration"', template)
        self.assertIn('name="duration_unit"', template)
        self.assertIn('data-order-preview-result', template)
        self.assertIn("PRE-TRADE ESTIMATE — NOT AN EXECUTED ORDER", terminal)
        self.assertIn("duration_unit:durationUnit", terminal)
        self.assertIn("preview.estimate", terminal)
        self.assertIn("estimate.payout", terminal)

    def test_terminal_timeframe_control_does_not_reference_out_of_scope_variable(self):
        from pathlib import Path
        chart = Path("static/js/deriv_pro_chart.js").read_text(encoding="utf-8")
        self.assertIn("label:b.textContent.trim()", chart)
        self.assertNotIn("label:x[0]", chart)

    def test_public_market_quote_loading_does_not_require_a_connected_trading_account(self):
        from pathlib import Path
        terminal = Path("static/js/trading_terminal.js").read_text(encoding="utf-8")
        quote_loader = terminal.split("async function loadQuote()", 1)[1].split("async function loadRecords()", 1)[0]
        self.assertIn("if(!symbol)return", quote_loader)
        self.assertNotIn("brokerReady()", quote_loader)

    def test_free_plan_is_system_managed_and_does_not_offer_cancellation(self):
        from pathlib import Path
        template = Path("apps/core/templates/core/billing.html").read_text(encoding="utf-8")
        self.assertIn("Free plan · managed by AlgoBot", template)
        self.assertIn("cancelButton.hidden=freePlan", template)
        self.assertIn("Included usage limits are enforced automatically", template)
        self.assertIn("data-cancel-subscription hidden", template)

    def test_payment_provider_buttons_use_image_logos_not_letter_placeholders(self):
        from pathlib import Path
        template = Path("apps/core/templates/core/billing.html").read_text(encoding="utf-8")
        self.assertIn("icons/payments/pesapal.svg", template)
        self.assertIn('src="https://framerusercontent.com/images/EW5SO1YUyLv7luuQQdXwh1wLKa4.svg', template)
        self.assertNotIn('aria-hidden="true">P</span>', template)
        self.assertNotIn('aria-hidden="true">S</span>', template)

    def test_global_anchored_dropdowns_replace_native_select_dialogs(self):
        from pathlib import Path
        base = Path("apps/core/templates/base.html").read_text(encoding="utf-8")
        dropdowns = Path("static/js/anchored_selects.js").read_text(encoding="utf-8")
        styles = Path("static/css/anchored_selects.css").read_text(encoding="utf-8")
        self.assertIn("anchored_selects.js", base)
        self.assertIn("anchored_selects.css", base)
        self.assertIn("select:not([multiple]):not([size])", dropdowns)
        self.assertNotIn(':not([data-native-select="true"])', dropdowns)
        self.assertIn("isHiddenSyncSelect(select)", dropdowns)
        self.assertIn("new Event('change', {bubbles:true})", dropdowns)
        self.assertIn("display: none !important", styles)
        self.assertIn("AlgoBotMarketAssets?.renderIcon", dropdowns)
        self.assertIn("role', 'combobox'", dropdowns)
        self.assertIn("ArrowDown", dropdowns)
        self.assertIn("Escape", dropdowns)
        self.assertIn("position: absolute", styles)
        self.assertIn(".ab-select-menu[hidden]", styles)

class ProductionReliabilityFrontendContractTests(SimpleTestCase):
    def test_backtesting_workspace_initialization_is_idempotent_and_retryable(self):
        from pathlib import Path

        script = Path("static/js/backtesting_workspace_fix.js").read_text(encoding="utf-8")
        self.assertIn("__algobotBacktestingWorkspaceFix", script)
        self.assertIn("focus to retry", script)
        self.assertIn("timeout=25000", script)
        self.assertIn("result[2].value===null", script)
        template = Path("apps/core/templates/core/backtesting.html").read_text(encoding="utf-8")
        self.assertIn("v=20261104-queue-recovery1", template)

    def test_frontend_contract_coalesces_repeated_catalog_and_account_reads(self):
        from pathlib import Path

        client = Path("static/js/core/frontend_data_contract.js").read_text(encoding="utf-8")
        self.assertIn("const externalSignal=options.signal,cancellable=Boolean(externalSignal);", client)
        self.assertIn("if(!cancellable&&inflight.has(key))return inflight.get(key)", client, "Only requests without caller-owned abort signals may share an in-flight promise.")
        self.assertIn("if(method==='GET'&&!cancellable)inflight.set(key,promise)", client)
        self.assertIn("getCacheTtl(url)", client)
        self.assertIn("market\\/(?:catalogue|broker-catalogue)", client)

    def test_service_runtime_uses_canonical_bearer_authenticated_transport_first(self):
        from pathlib import Path

        runtime = Path("static/js/core/service_runtime.js").read_text(encoding="utf-8")
        self.assertIn("const canonical=window.AlgoBotFrontendData?.request", runtime)
        self.assertLess(
            runtime.index("const canonical=window.AlgoBotFrontendData?.request"),
            runtime.index("const client=window.AlgoBotAPI?.apiClient"),
        )

    def test_ai_api_tries_bearer_jwt_before_csrf_protected_session_auth(self):
        from pathlib import Path

        views = Path("apps/ai_engine/views.py").read_text(encoding="utf-8")
        self.assertIn(
            "@decorators.authentication_classes([JWTAuthentication, SessionAuthentication])",
            views,
        )


class BillingIndependentLoadingContractTests(SimpleTestCase):
    def test_plan_catalogue_does_not_wait_for_subscription_and_entitlement_reads(self):
        from pathlib import Path
        template = Path("apps/core/templates/core/billing.html").read_text(encoding="utf-8")
        self.assertIn("Promise.allSettled", template)
        self.assertIn("api('/billing/status/')", template)
        self.assertIn("api('/billing/entitlements/')", template)
        self.assertIn("api('/billing/plans/')", template)
        self.assertIn("renderPlans(catalog,activePlan", template)
        self.assertIn("const renderAvailablePlans=()=>", template)
        self.assertIn("plansSnapshot=data;renderAvailablePlans();", template)
        self.assertIn("Promise.allSettled([statusPromise,entitlementsPromise])", template)
        self.assertIn("live plan catalogue is temporarily unavailable", template)
        self.assertNotIn("const [status,ent,plansData]=await Promise.all", template)


class WorkspaceTabsContractTests(SimpleTestCase):
    def test_backtesting_job_status_separates_queued_from_running(self):
        from pathlib import Path
        root = Path(__file__).resolve().parents[3]
        template = (root / "apps/core/templates/core/backtesting.html").read_text()
        script = (root / "static/js/backtesting_workspace_fix.js").read_text()
        self.assertIn("data-backtest-pending", template)
        self.assertIn("data-backtest-pending", script)
        self.assertIn("rows.filter(x=>String(x.status).toLowerCase()==='running').length", script)
        self.assertIn("rows.filter(x=>String(x.status).toLowerCase()==='pending').length", script)

    def test_enterprise_workspace_bootstrap_does_not_call_missing_legacy_account_menu(self):
        from pathlib import Path
        script = (Path(__file__).resolve().parents[3] / "static/js/enterprise_templates.js").read_text()
        self.assertNotIn("accountMenu();", script)
        self.assertNotIn("async function tradingTerminal(", script)
        self.assertNotIn("function drawCandles(", script)
        self.assertIn("$$('.enterprise-page').forEach(page =>", script)
        self.assertIn("$$('.data-page').forEach(dataPage)", script)
        self.assertNotIn("function theme()", script)
        self.assertNotIn("function shell()", script)

    def test_billing_and_developer_navigation_use_in_place_workspace_tabs(self):
        from pathlib import Path
        root = Path(__file__).resolve().parents[3]
        script = (root / "static/js/workspace_tabs.js").read_text()
        base = (root / "apps/core/templates/base.html").read_text()
        self.assertIn("workspace_tabs.js", base)
        self.assertIn("data-workspace-tabs", script)
        self.assertIn("aria-selected", script)
        self.assertIn("history.replaceState", script)
        for name, ids in (
            ("apps/core/templates/core/billing.html", ("billing-overview", "billing-plans", "billing-invoices", "billing-payments", "billing-usage", "billing-settings")),
            ("apps/developer/templates/developer/dashboard.html", ("dev-overview", "dev-api-keys", "dev-documentation", "dev-webhooks", "dev-code-examples", "dev-sandbox")),
        ):
            template = (root / name).read_text()
            self.assertIn("data-workspace-tab-content", template)
            self.assertIn("data-workspace-tabs", template)
            for panel_id in ids:
                self.assertIn(f'href="#{panel_id}"', template)
                self.assertIn(f'id="{panel_id}"', template)

class GlobalThemeShellContractTests(SimpleTestCase):
    def test_shared_theme_contract_is_loaded_after_all_global_and_page_shell_styles(self):
        from pathlib import Path
        root = Path(__file__).resolve().parents[3]
        base = (root / "apps/core/templates/base.html").read_text(encoding="utf-8")
        sidebar = (root / "static/css/sidebar_responsive_contract.css").read_text(encoding="utf-8")
        topbar = (root / "static/css/topbar_security_controls.css").read_text(encoding="utf-8")
        workspace = (root / "static/css/workspace_theme_contract.css").read_text(encoding="utf-8")
        css = sidebar + topbar + workspace
        self.assertNotIn("theme_shell_contract.css", base)
        self.assertIn("sidebar_responsive_contract.css", base)
        self.assertIn("topbar_security_controls.css", base)
        self.assertIn("workspace_theme_contract.css", base)
        self.assertIn(".mobile-menu-button", css)
        self.assertIn(".sidebar-toggle", css)
        self.assertIn(".app-sidebar", css)
        self.assertIn(".sidebar-backdrop", css)
        self.assertIn(".topbar-account-menu", css)
        self.assertIn(".topbar-notification-menu", css)
        self.assertIn(".topbar-profile-menu", css)
        for token in ("var(--bg)", "var(--panel)", "var(--panel2)", "var(--text)", "var(--muted)", "var(--line)", "var(--accent)"):
            self.assertIn(token, css)

    def test_shared_navigation_menu_has_theme_aware_icon_and_open_states(self):
        from pathlib import Path
        root = Path(__file__).resolve().parents[3]
        css = "".join((root / path).read_text(encoding="utf-8") for path in (
            "static/css/sidebar_responsive_contract.css",
            "static/css/topbar_security_controls.css",
            "static/css/workspace_theme_contract.css",
        ))
        self.assertIn(".mobile-menu-button .material-symbols-rounded", css)
        self.assertIn('.app-sidebar nav a[aria-current="page"]', css)
        self.assertIn(".topbar-profile-menu form button", css)
        self.assertIn(".sidebar-backdrop", css)
        self.assertIn("background:var(--panel2)!important", css)
        self.assertIn("color:var(--text)!important", css)



class GlobalThemeNavigationPersistenceRegressionTests(SimpleTestCase):
    def test_local_explicit_theme_preference_wins_over_stale_account_response(self):
        from pathlib import Path
        shell = (Path(__file__).resolve().parents[3] / "static/js/base_shell.js").read_text(encoding="utf-8")
        self.assertIn(
            "const preference=validThemes.has(stored)?stored:(validThemes.has(prefs.theme)?prefs.theme:(validThemes.has(current)?current:'dark'));",
            shell,
        )

    def test_inflight_preferences_response_never_broadcasts_stale_theme(self):
        from pathlib import Path
        shell = (Path(__file__).resolve().parents[3] / "static/js/base_shell.js").read_text(encoding="utf-8")
        self.assertIn("let effectivePrefs=prefs;", shell)
        self.assertIn("effectivePrefs={...prefs,theme:validThemes.has(latest)?latest:document.documentElement.dataset.theme};", shell)
        self.assertIn("detail:effectivePrefs", shell)
        self.assertNotIn("detail:prefs", shell)
        self.assertIn("if(themeInteractionVersion!==preferenceLoadVersion)", shell)

    def test_settings_page_uses_local_theme_before_server_default(self):
        from pathlib import Path
        script = (Path(__file__).resolve().parents[3] / "static/js/core/settings_preferences.js").read_text(encoding="utf-8")
        self.assertIn("const effectiveTheme = ['light','dark','system'].includes(storedTheme) ? storedTheme", script)
        self.assertIn("(['light','dark','system'].includes(prefs.theme) ? prefs.theme", script)

    def test_navigation_and_settings_scripts_have_fresh_cache_contracts(self):
        from pathlib import Path
        root = Path(__file__).resolve().parents[3]
        base = (root / "apps/core/templates/base.html").read_text(encoding="utf-8")
        settings = (root / "apps/core/templates/core/settings.html").read_text(encoding="utf-8")
        self.assertIn("theme-navigation-stability3", base)
        self.assertIn("theme-preference-stability2", settings)
