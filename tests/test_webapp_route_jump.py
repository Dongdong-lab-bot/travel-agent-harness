"""用真实聊天按钮和选项卡复现慢请求，关闭地图 SDK 和外部网络。"""
from pathlib import Path

import pytest

WEB = Path(__file__).resolve().parents[1] / "webapp"
pw = pytest.importorskip("playwright.sync_api")


@pytest.fixture(scope="module")
def browser():
    with pw.sync_playwright() as driver:
        paths = [driver.chromium.executable_path,
                 "C:/Program Files/Google/Chrome/Application/chrome.exe",
                 "C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe",
                 "/usr/bin/chromium", "/usr/bin/google-chrome"]
        executable = next((path for path in paths if Path(path).is_file()), None)
        if not executable:
            pytest.skip("需要 Chromium")
        instance = driver.chromium.launch(executable_path=executable)
        yield instance
        instance.close()


@pytest.mark.parametrize("width", [390, 1440])
def test_jump_from_budget_before_network_returns(browser, width):
    page = browser.new_page(viewport={"width": width, "height": 844})
    page.set_default_timeout(3000)
    page.set_content((WEB / "index.html").read_text(encoding="utf-8").split("<script")[0])
    page.add_style_tag(path=str(WEB / "style.css"))
    for file in ("md.js", "app.js", "gallery.js"):
        page.add_script_tag(path=str(WEB / file))
    page.evaluate("""() => {
      document.querySelector('#view-chat').classList.add('on');
      window.EventSource = class {close() {}};
      window.waiting = [];
      const versions = ['old','new'].map((message_id,i) => ({message_id,no:i+1}));
      window.art = id => ({id,message_id:id,payload:{mode:'walking',
        from:{name:id,location:{lat:22.54,lng:114.05}},
        to:{name:'终点',location:{lat:22.55,lng:114.06}}}});
      App.api = async path => {
        if (path.endsWith('/opening')) return {
          conversation:{id:'c',messages:versions.map(v => ({
            id:v.message_id,role:'assistant',content:'路线',status:'done'}))},
          route_versions:versions,artifacts:{routes:[art('new')]}};
        if (path.endsWith('kind=route')) return {items:[art('old'),art('new')]};
        if (path.endsWith('kind=trains')) return {items:[]};
        return new Promise(resolve => waiting.push(resolve));
      };
    }""")
    for file in ("tabs.js", "chat.js"):
        page.add_script_tag(path=str(WEB / file))
    page.evaluate("Chat.open('c')")
    page.evaluate("Tabs.setTab('budget')")
    page.locator('[data-route="new"]').click()
    assert page.locator('#tabs .on').get_attribute('data-tab') == 'route'
    assert page.locator('#route-sheet').is_visible()
    assert page.evaluate("waiting.length") == 0
    if width == 390:
        assert page.locator('#panel.on').count() == 1

    def jump():
        page.evaluate("""() => {
          Tabs.setTab('budget');
          document.querySelector('[data-route="old"]').click();
        }""")
        assert page.locator('#tabs .on').get_attribute('data-tab') == 'route'
        assert page.locator('#tab-body [role=status]').is_visible()
        assert not page.locator('#route-map').is_visible()

    jump()
    page.evaluate("Tabs.setTab('budget'); waiting.shift()(art('old'))")
    assert page.locator('#tabs .on').get_attribute('data-tab') == 'budget'
    jump()
    page.evaluate("Tabs.showVersion('new'); waiting.shift()(art('old'))")
    assert "new" in page.locator('#route-sheet').inner_text()
    jump()
    page.evaluate("waiting.shift()(null)")
    page.get_by_role("button", name="重试", exact=True).click()
    page.evaluate("waiting.shift()(art('old'))")
    assert "old" in page.locator('#route-sheet').inner_text()
    page.close()
