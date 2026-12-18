import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from fbtmeeter import devices
from fbtmeeter.engine import Engine
from fbtmeeter.server import make_server
from tests.test_channels import FakeSD

try:
    from playwright.sync_api import sync_playwright
except Exception:  # noqa: BLE001
    sync_playwright = None

SHOTS = os.environ.get("FBT_SHOTS")


@unittest.skipIf(sync_playwright is None, "Playwright não disponível")
class UiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.p = mock.patch.object(devices, "sd", FakeSD())
        cls.p.start()
        cls.tmp = tempfile.TemporaryDirectory()
        cls.eng = Engine(sample_rate=48000, block=256, net_options={"enable_discovery": False})
        from tests.test_shell import FakeReg, FakeTray
        from fbtmeeter.shell import Shell
        cls.shell = Shell(Path(cls.tmp.name), lambda: None, lambda: None, tray_factory=FakeTray, reg=FakeReg())
        from tests.test_macros import FakeBackend
        from fbtmeeter.macros import MacroService
        cls.be = FakeBackend()
        cls.macros = MacroService(cls.eng, Path(cls.tmp.name), backend=cls.be)
        cls.srv = make_server(cls.eng, 0, Path(cls.tmp.name), None, None, cls.shell, cls.macros)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.url = f"http://127.0.0.1:{cls.srv.server_address[1]}/"
        cls.pw = sync_playwright().start()
        try:
            cls.browser = cls.pw.chromium.launch()
        except Exception as exc:  # noqa: BLE001
            cls.pw.stop()
            cls.p.stop()
            raise unittest.SkipTest(f"Chromium indisponível: {exc}")

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()
        cls.eng.stop()
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.p.stop()
        cls.tmp.cleanup()

    def setUp(self):
        self.page = self.browser.new_page(viewport={"width": 1360, "height": 800})
        self.errors = []
        self.page.on("pageerror", lambda e: self.errors.append(str(e)))
        self.page.on("console", lambda m: self.errors.append(m.text) if m.type == "error" else None)
        self.page.goto(self.url)
        self.page.wait_for_selector("#strips .card")
        self.addCleanup(self.page.close)

    def tearDown(self):
        self.assertEqual(self.errors, [])

    def until(self, cond, timeout=5.0):
        """Espera uma condição (sem eval: a página tem CSP restritiva de propósito)."""
        t0 = time.time()
        while time.time() - t0 < timeout:
            if cond():
                return
            time.sleep(0.05)
        self.fail("condição não atingida")

    def power_text(self):
        return self.page.inner_text("#pwr")

    def test_three_visible_with_side_scroll(self):
        pg = self.page
        self.assertEqual(pg.locator("#strips .card").count(), 10)
        self.assertEqual(pg.locator("#buses .card").count(), 12)
        w = pg.evaluate("""() => { const s = document.querySelector('#strips'); const c = [...s.children].map(x => x.getBoundingClientRect().width);
            return {box: s.clientWidth, scroll: s.scrollWidth, card: c[0]} }""")
        self.assertAlmostEqual(w["card"] * 3 + 16, w["box"], delta=4)    # 3 cabem na tela
        self.assertGreater(w["scroll"], w["box"] * 3)                   # o resto só aparece rolando
        first_hidden = pg.evaluate("""() => { const s = document.querySelector('#strips'); const r = s.getBoundingClientRect();
            return s.children[5].getBoundingClientRect().left >= r.right }""")
        self.assertTrue(first_hidden)
        pg.click('.nav[data-s="in"][data-d="1"]')
        self.until(lambda: pg.evaluate("() => document.querySelector('#strips').scrollLeft") > 100)
        pg.select_option("#nIn", "5")
        w5 = pg.evaluate("() => document.querySelector('#strips').children[0].getBoundingClientRect().width")
        self.assertLess(w5, w["card"])
        pg.select_option("#nIn", "3")
        if SHOTS:
            pg.evaluate("() => { const s = document.querySelector('#strips'); s.style.scrollBehavior = 'auto'; s.scrollLeft = 0 }")
            time.sleep(0.4)
            pg.click("#pwr")
            self.until(lambda: "DESLIGADO" not in self.power_text())
            kn = pg.locator('#strips .card[data-id="HW1"] .knob.dn')
            kn.focus()
            pg.keyboard.press("ArrowUp"); pg.keyboard.press("ArrowUp")
            pg.select_option("#lat", "256")
            time.sleep(0.5)
            pg.screenshot(path=os.path.join(SHOTS, "ui.png"))

    def test_power_noise_routes_latency_and_exclusive(self):
        pg, eng = self.page, self.eng
        pg.click("#pwr")
        self.until(lambda: "LIGADO" in self.power_text() and "DESLIGADO" not in self.power_text())
        self.assertTrue(eng.running)
        card = pg.locator('#strips .card[data-id="HW1"]')
        card.locator(".knob.dn").focus()
        pg.keyboard.press("ArrowUp"); pg.keyboard.press("ArrowUp")
        time.sleep(0.3)
        self.assertEqual(eng.strip("HW1").noise, 2)
        self.assertEqual(card.locator(".knob.dn").evaluate("e => e.parentElement.querySelector('.v').textContent"), "2")
        pg.keyboard.press("ArrowDown"); pg.keyboard.press("ArrowDown")
        time.sleep(0.3)
        self.assertEqual(eng.strip("HW1").noise, 0)
        for name, key in (("Comp", "comp"), ("Gate", "gate")):
            card.locator(f'.knob[aria-label="{name}"]').focus()
            for _ in range(10):
                pg.keyboard.press("ArrowUp")
            time.sleep(0.3)
            self.assertGreater(getattr(eng.strip("HW1"), key), 2)
            card.locator(f'.knob[aria-label="{name}"]').dblclick()
            time.sleep(0.3)
            self.assertEqual(getattr(eng.strip("HW1"), key), 0)
        card.locator('.routes button[data-bus="A2"]').click()
        card.locator('.b-mute').click()
        time.sleep(0.3)
        self.assertIn("A2", eng.strip("HW1").routes)
        self.assertTrue(eng.strip("HW1").mute)
        pg.select_option("#lat", "128")
        time.sleep(0.8)
        self.assertEqual(eng.block, 128)
        self.assertTrue(eng.running)
        pg.select_option("#rate", "44100")
        time.sleep(0.8)
        self.assertEqual((eng.rate_mode, eng.sample_rate), (44100, 44100))
        pg.select_option("#rate", "auto")
        time.sleep(0.8)
        self.assertEqual(eng.rate_mode, "auto")
        pg.check("#excl")
        time.sleep(0.8)
        self.assertTrue(eng.exclusive)
        pg.click("#pwr")
        time.sleep(0.5)
        self.assertFalse(eng.running)

    def test_potato_look_header_does_not_wrap_and_thumb_shows_db(self):
        pg = self.page
        for width in (1360, 1900):
            pg.set_viewport_size({"width": width, "height": 800})
            hh = pg.evaluate("() => document.querySelector('header').getBoundingClientRect().height")
            self.assertLessEqual(hh, 42)
        thumb = pg.locator('#strips .card[data-id="HW1"] .thumb')
        self.assertEqual(thumb.inner_text(), "0.0")
        self.assertEqual(pg.locator('#strips .card[data-id="HW1"] .routes button').count(), 12)
        self.assertEqual(pg.locator('#strips .card[data-id="HW1"] .routes button').first.inner_text(), "▶A1")
        self.assertIn("Fader Gain", pg.locator('#buses .card[data-id="A1"] .vname').inner_text())

    def test_pick_asio_device_and_left_right_channels(self):
        pg, eng = self.page, self.eng
        pg.click("#pwr")
        self.until(lambda: "LIGADO" in self.power_text() and "DESLIGADO" not in self.power_text())
        card = pg.locator('#strips .card[data-id="HW2"]')
        card.locator("select").nth(1).select_option("Interface 8x8 [ASIO]")
        time.sleep(1.0)
        self.assertEqual(eng.strip("HW2").device, "Interface 8x8 [ASIO]")
        sels = card.locator("select")
        self.assertEqual(sels.count(), 4)   # origem, dispositivo, canal L, canal R
        card.locator(".row select").nth(0).select_option("5")
        card.locator(".row select").nth(1).select_option("6")
        time.sleep(1.0)
        s = eng.strip("HW2")
        self.assertEqual((s.ch_l, s.ch_r), (5, 6))
        self.assertTrue(eng.state()["strips"][1]["status"].startswith("ok"))
        self.assertEqual(card.locator(".row select").nth(0).locator("option").count(), 9)  # auto + 8 canais
        pg.click("#pwr")

    def test_diagnostics_dialog_lists_devices_and_explains_problems(self):
        pg = self.page
        pg.click("#diagbtn")
        self.until(lambda: pg.is_visible("#diag"))
        txt = pg.inner_text("#diagtxt")
        self.assertIn("Interface 8x8", txt)
        self.assertIn("APIs de áudio", txt)
        self.assertTrue(pg.inner_text("#diagprob").strip())
        pg.click("#diagclose")
        self.until(lambda: not pg.is_visible("#diag"))

    def test_receiver_dialog_maps_stream_to_output(self):
        pg, eng = self.page, self.eng
        pg.click("#rxbtn")
        self.until(lambda: pg.is_visible("#rx"))
        self.assertIn("Nenhum áudio", pg.inner_text("#rxlist"))
        pg.click("#rxrefresh")                                   # atualizar não quebra nada
        eng.net.streams = lambda: [{"name": "PC2-MIC", "from": "1.2.3.4", "host": "PC2", "state": "recebendo"}]
        self.until(lambda: pg.locator("#rxlist [data-n=PC2-MIC]").count() == 1, 6)
        sel = pg.locator("#rxlist [data-n=PC2-MIC] select")
        choice = sel.locator("optgroup[label^=Dispositivo] option").first.get_attribute("value")
        self.assertTrue(choice.startswith("dev:"))
        value = choice[4:]
        sel.select_option(choice)
        self.until(lambda: any(s.source == "vban" and s.vban_name == "PC2-MIC" for s in eng.strips), 6)
        st = next(s for s in eng.strips if s.vban_name == "PC2-MIC")
        bus = next(b for b in eng.buses if b.id in st.routes)
        self.until(lambda: bus.device == value, 6)
        self.assertEqual(st.routes, [bus.id])
        # só uma entrada do FBT Meeter: fica como entrada VBAN, sem rota e sem mexer na placa
        sel.select_option("strip")
        self.until(lambda: st.routes == [] and not bus.device, 6)
        self.assertEqual(st.source, "vban")
        # uma saída (A/B) do FBT Meeter: roteia para ela sem alterar o dispositivo dessa saída
        sel.select_option("bus:B1")
        self.until(lambda: st.routes == ["B1"], 6)
        self.assertEqual(st.source, "vban")
        # a entrada VBAN da tela principal também tem o botão do OBS
        card = pg.locator("#strips .card").filter(has=pg.locator("input[value=PC2-MIC]")).first
        self.assertEqual(card.locator("button", has_text="OBS: copiar link").count(), 1)
        sel.select_option("")
        self.until(lambda: not any(s.vban_name == "PC2-MIC" for s in eng.strips), 6)
        self.until(lambda: not bus.device, 6)
        self.assertTrue(pg.locator("#rxlist [data-n=PC2-MIC] button", has_text="OBS: copiar link").count() == 1)
        pg.click("#rxclose")
        eng.stop()

    def test_input_source_app_shows_program_picker(self):
        pg, eng = self.page, self.eng
        card = pg.locator("#strips .card").nth(2)
        card.locator('select[aria-label="Origem"]').select_option("app")
        self.until(lambda: eng.strips[2].source == "app", 6)
        sel = card.locator('select[aria-label="Programa"]')
        self.until(lambda: sel.count() == 1 and sel.is_visible(), 6)
        eng.set_strip(eng.strips[2].id, app_name="Discord.exe")
        card.locator('select[aria-label="Origem"]').select_option("device")
        self.until(lambda: eng.strips[2].source == "device", 6)

    def test_input_source_both_shows_vban_send_fields(self):
        pg, eng = self.page, self.eng
        card = pg.locator("#strips .card").nth(3)
        card.locator("select[aria-label=Origem]").select_option("both")
        self.until(lambda: eng.strips[3].source == "both" and eng.strips[3].send_name, 6)
        self.until(lambda: card.locator("input[aria-label='Nome do stream VBAN enviado']").input_value() != "", 6)
        card.locator("select[aria-label=Origem]").select_option("device")
        self.until(lambda: eng.strips[3].source == "device", 6)

    def test_reset_button_asks_confirmation(self):
        pg, eng = self.page, self.eng
        eng.set_strip("HW2", gain_db=6.0)
        pg.click("#optbtn")
        self.until(lambda: pg.is_visible("#opts"))
        pg.click("#o_reset")
        self.until(lambda: pg.is_visible("#ask"), 4)
        self.assertIn("Restaurar TODAS", pg.inner_text("#asktxt"))
        pg.click("#askno")                                      # cancelou: nada muda
        time.sleep(0.3)
        self.assertEqual(eng.strip("HW2").gain_db, 6.0)
        pg.click("#o_reset")
        self.until(lambda: pg.is_visible("#ask"), 4)
        pg.click("#askyes")
        self.until(lambda: eng.strip("HW2").gain_db == 0.0, 6)
        pg.click("#optclose")

    def test_save_preset_with_accented_name(self):
        pg = self.page
        pg.click("#psave")
        self.until(lambda: pg.is_visible("#ask"), 4)
        pg.fill("#askin", "Configuração live")
        pg.click("#askyes")
        self.until(lambda: "Configuração live" in [o.text_content() for o in pg.query_selector_all("#presets option")], 6)

    def test_delete_preset_asks_confirmation(self):
        pg = self.page
        pg.click("#psave")
        self.until(lambda: pg.is_visible("#ask"), 4)
        pg.fill("#askin", "Apagar me")
        pg.click("#askyes")
        self.until(lambda: "Apagar me" in [o.text_content() for o in pg.query_selector_all("#presets option")], 6)
        pg.select_option("#presets", "Apagar me")
        pg.click("#pdel")
        self.until(lambda: pg.is_visible("#ask"), 4)
        pg.click("#askyes")
        self.until(lambda: "Apagar me" not in [o.text_content() for o in pg.query_selector_all("#presets option")], 6)

    def test_macro_numbers_and_mini_panel_with_reorder(self):
        pg, eng = self.page, self.eng
        mk = lambda n: {"id": "", "label": n, "hotkey": "", "actions": [{"type": "mute", "target": "strip", "id": "HW1", "mode": "toggle"}]}
        self.macros.replace_buttons([mk("Um"), mk("Dois"), mk("Tres")])
        ids = [b["id"] for b in self.macros.buttons]
        pg.goto(self.url + "macros")
        pg.wait_for_selector("#grid .mb")
        self.until(lambda: [pg.locator("#grid .mb .n").nth(i).inner_text() for i in range(3)] == ["1", "2", "3"])
        pg.locator("#grid .mb .fav").nth(2).click()                            # estrela no próprio botão: vai para o painel
        self.until(lambda: self.macros.panel == [ids[2]], 6)
        pg.locator("#grid .mb .fav").nth(0).click()                            # 2ª estrela
        self.until(lambda: self.macros.panel == [ids[2], ids[0]], 6)
        self.macros.set_panel([ids[0], ids[2]])
        pg.goto(self.url + "mini")
        pg.wait_for_selector("#grid .mb")
        self.assertEqual(pg.locator("#grid .mb .t").all_inner_texts(), ["Um", "Tres"])
        self.assertEqual(pg.locator("#grid .mb .n").all_inner_texts(), ["1", "3"])
        self.assertFalse(pg.is_visible("#org"))                                # controles ocultos por padrão
        pg.click("#grid", button="right")                                      # botão direito: mostra
        self.until(lambda: pg.is_visible("#org") and pg.is_visible("#cfg"))
        pg.click("#grid", button="right")                                      # e oculta de novo
        self.until(lambda: not pg.is_visible("#org"))
        pg.click("#grid", button="right")
        self.until(lambda: pg.is_visible("#org"))
        pg.click("#grid .mb >> nth=0")                                         # clicar aciona o macro
        self.until(lambda: eng.strip("HW1").mute, 6)
        eng.set_strip("HW1", mute=False)
        pg.goto(self.url + "macros")                                           # favorito direto pelo editor do botão
        pg.wait_for_selector("#grid .mb")
        pg.locator("#grid .mb").nth(1).click(button="right")
        self.until(lambda: pg.is_visible("#dlg"))
        pg.check("#dfav")
        pg.click("#dsave")
        self.until(lambda: self.macros.panel == [ids[0], ids[2], ids[1]], 6)
        pg.goto(self.url + "mini")
        pg.wait_for_selector("#grid .mb")
        self.macros.set_panel([ids[0], ids[2]])
        self.until(lambda: pg.locator("#grid .mb").count() == 2, 6)
        pg.click("#grid", button="right")
        self.until(lambda: pg.is_visible("#org"))
        pg.click("#org")
        pg.locator("#grid .mb").nth(1).drag_to(pg.locator("#grid .mb").nth(0))   # arrastar: reorganiza
        self.until(lambda: self.macros.panel == [ids[2], ids[0]], 6)
        pg.locator("#grid .mb").nth(1).locator(".x").click()                    # tirar do painel
        self.until(lambda: self.macros.panel == [ids[2]], 6)
        self.macros.replace_buttons([])                                         # não vaza para os outros testes

    def test_macro_window_create_hotkey_run_rename_and_delete(self):
        pg, eng = self.page, self.eng
        pg.goto(self.url + "macros")
        pg.wait_for_selector("#add")
        pg.click("#add")
        self.until(lambda: pg.is_visible("#dlg"))
        pg.fill("#dname", "Mutar mic")
        pg.focus("#dkey")
        pg.keyboard.press("Control+Alt+M")
        self.until(lambda: pg.input_value("#dkey") == "Ctrl+Alt+M")
        pg.locator("#acts select").nth(2).select_option("HW1")
        pg.click("#dsave")
        self.until(lambda: pg.locator("#grid .mb").count() == 1, 6)
        self.assertIn("Ctrl+Alt+M", pg.inner_text("#grid"))
        self.until(lambda: not pg.is_visible("#dlg"))
        pg.click("#edit")                                         # sai do modo edição ("Pronto" -> "Editar")
        self.assertEqual(pg.inner_text("#edit"), "Editar")
        pg.click("#grid .mb")
        self.until(lambda: eng.strip("HW1").mute, 6)
        self.until(lambda: "on" in (pg.locator("#grid .mb").get_attribute("class") or ""), 6)
        self.until(lambda: self.macros.active and len(self.be.bound) == 1, 6)     # salvar com atalho já liga os atalhos
        self.until(lambda: "✓" in pg.inner_text("#grid"), 6)
        pg.keyboard.press("Escape")
        pg.check("#onstart")
        self.until(lambda: self.macros.active_on_start, 6)
        pg.click("#grid .mb", button="right")                     # botão direito: editar (renomear + cor)
        self.until(lambda: pg.is_visible("#dlg"))
        pg.fill("#dname", "Silenciar")
        pg.fill("#dcolor", "#e74c3c")
        pg.click("#dsave")
        self.until(lambda: "Silenciar" in pg.inner_text("#grid"), 6)
        self.assertEqual(self.macros.buttons[0]["color"], "#e74c3c")
        self.until(lambda: not pg.is_visible("#dlg"))
        bg = lambda: pg.locator("#grid .mb").evaluate("e => getComputedStyle(e).backgroundColor")
        self.until(lambda: "231, 76, 60" in bg(), 3)               # o fundo realmente ficou com a cor escolhida (#e74c3c)
        pg.click("#grid .mb")                                      # acionar: pisca
        self.until(lambda: "flash" in (pg.locator("#grid .mb").get_attribute("class") or ""), 2)
        self.until(lambda: "flash" not in (pg.locator("#grid .mb").get_attribute("class") or ""), 3)
        self.macros.run(self.macros.buttons[0]["id"])             # acionado por atalho/outra janela: também pisca
        self.until(lambda: "flash" in (pg.locator("#grid .mb").get_attribute("class") or ""), 2)
        pg.click("#grid .mb", button="right")
        self.until(lambda: pg.is_visible("#dlg"))
        pg.click("#ddel")
        pg.click("#ddel")
        self.until(lambda: pg.locator("#grid .mb").count() == 0, 6)
        eng.set_strip("HW1", mute=False)
        self.macros.set_active(False)
        self.macros.set_active_on_start(False)
        pg.goto(self.url)

    def test_options_dialog_macro_start_visibility(self):
        pg = self.page
        pg.click("#optbtn")
        self.until(lambda: pg.is_visible("#opts"))
        self.until(lambda: pg.is_disabled("#o_mc_show"))
        pg.check("#o_mc_on")
        self.until(lambda: self.macros.active_on_start and not pg.is_disabled("#o_mc_show"), 4)
        pg.check("#o_mc_show")
        self.until(lambda: self.macros.show_on_start, 4)
        pg.uncheck("#o_mc_show")
        pg.uncheck("#o_mc_on")
        self.until(lambda: not self.macros.active_on_start and not self.macros.show_on_start, 4)
        pg.click("#optclose")

    def test_options_dialog_toggles_autostart_and_tray(self):
        pg = self.page
        pg.click("#optbtn")
        self.until(lambda: pg.is_visible("#opts"))
        pg.check("#o_auto")
        pg.check("#o_tray")
        self.until(lambda: self.shell.get()["autostart"] and self.shell.get()["tray"])
        pg.uncheck("#o_auto")
        self.until(lambda: not self.shell.get()["autostart"])
        pg.click("#optclose")
        self.until(lambda: not pg.is_visible("#opts"))

    def test_vban_source_shows_name_field_and_bus_host_field(self):
        pg, eng = self.page, self.eng
        card = pg.locator('#strips .card[data-id="HW4"]')
        card.locator("select").first.select_option("vban")
        card.locator('input[aria-label="Nome do stream VBAN"]').fill("Jogo")
        card.locator('input[aria-label="Nome do stream VBAN"]').press("Enter")
        pg.locator('#buses .card[data-id="B1"] select').first.select_option("vban")
        time.sleep(0.5)
        bus = pg.locator('#buses .card[data-id="B1"]')
        self.assertEqual(bus.locator('input[aria-label="IP ou nome do PC de destino"]').count(), 0)   # destino sempre automático
        auto = bus.locator('input[aria-label="Porta automática"]')
        port = bus.locator('input[aria-label="Porta VBAN de destino"]')
        self.assertTrue(auto.is_checked())
        self.assertTrue(port.is_disabled())
        auto.uncheck()
        self.until(lambda: eng.bus("B1").vban_port == 6980)
        port.fill("7000"); port.press("Enter")
        self.until(lambda: eng.bus("B1").vban_port == 7000)
        auto.check()
        self.until(lambda: eng.bus("B1").vban_port == 0)
        self.assertEqual(eng.strip("HW4").vban_name, "Jogo")
        self.assertEqual(eng.strip("HW4").source, "vban")
        self.assertEqual(eng.bus("B1").target, "vban")
        # nome automático gerado e mostrado no campo (editável)
        self.until(lambda: bus.locator('input[aria-label="Nome do stream VBAN"]').input_value().endswith("-B1"))
        self.assertTrue(eng.bus("B1").vban_name.endswith("-B1"))
        inp = bus.locator('input[aria-label="Nome do stream VBAN"]')
        inp.fill("Voz")
        inp.press("Enter")
        time.sleep(0.4)
        self.assertEqual(eng.bus("B1").vban_name, "Voz")
        # placa de som + VBAN na mesma saída
        pg.locator('#buses .card[data-id="B1"] select').first.select_option("both")
        time.sleep(0.5)
        self.assertEqual(eng.bus("B1").target, "both")
        self.assertEqual(bus.locator('select[aria-label="Dispositivo de áudio"]').count(), 1)
        self.assertEqual(bus.locator('input[aria-label="Porta VBAN de destino"]').count(), 1)
        self.assertEqual(bus.locator('input[aria-label="Nome do stream VBAN"]').input_value(), "Voz")
        # entrada VBAN tem a lista de streams detectados
        self.assertEqual(card.locator('select[aria-label="Streams detectados na rede"]').count(), 1)


if __name__ == "__main__":
    unittest.main()
