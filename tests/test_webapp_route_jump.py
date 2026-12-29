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
            id:v.message_id,role:'assistant',meta:{sources:1},status:'done',
            content:'[查看预订页](https://hk.trip.com/hotels/detail/?hotelId=7&rooms=1)'}))},
          itinerary_versions:versions.map(v=>({...v,artifact_id:v.message_id})),
          stay_versions:versions,
          route_versions:versions,artifacts:{routes:[art('new')]}};
        if (path.endsWith('kind=lodging')) return {items:[art('old')]};
        if (path.endsWith('kind=route')) return {items:[art('old'),art('new')]};
        if (path.endsWith('kind=trains')) return {items:[]};
        return new Promise(resolve => waiting.push(resolve));
      };
    }""")
    for file in ("tabs.js", "chat.js"):
        page.add_script_tag(path=str(WEB / file))
    page.evaluate("Chat.open('c')")
    link = page.locator('#messages a').first
    assert link.get_attribute("href") == "https://hk.trip.com/hotels/detail/?hotelId=7&rooms=1"
    assert link.get_attribute("target") == "_blank"
    assert page.locator('link[rel=preconnect][href="https://hk.trip.com"]').count() == 1
    page.context.route("https://hk.trip.com/**", lambda route: route.fulfill(body="ok"))
    with page.expect_popup() as popup:
        link.click()
    assert popup.value.url == link.get_attribute("href")
    assert popup.value.evaluate("window.opener === null")
    assert "hk.trip.com" in page.locator("#toast").inner_text()
    popup.value.close()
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
    for kind, tab in [("plan", "flow"), ("stay", "stays"), ("sources", "sources")]:
        page.evaluate("""kind => {
          Tabs.setTab('budget');
          const el = document.querySelector('[data-' + kind + '="old"]');
          el.click(); el.click();
        }""", kind)
        assert page.locator('#tabs .on').get_attribute('data-tab') == tab
        assert page.locator('#tab-body [role=status]').is_visible()
        assert page.evaluate("waiting.length") == 1
        page.evaluate("Tabs.setTab('budget'); waiting.shift()(art('old'))")
        assert page.locator('#tabs .on').get_attribute('data-tab') == "budget"
        assert not page.locator('#tab-body [role=status]').count()
    page.evaluate("Tabs.showPlanVersion('old'); waiting.shift()(null)")
    page.locator('#tab-body [role=alert] button').click()
    page.evaluate("waiting.shift()(art('old'))")
    page.evaluate("Tabs.showPlanVersion('old')")
    assert page.evaluate("waiting.length") == 0
    page.close()


def test_stop_before_send_returns_and_ignore_late_events(browser):
    page = browser.new_page(viewport={"width": 390, "height": 844})
    page.set_default_timeout(3000)
    page.set_content((WEB / "index.html").read_text(encoding="utf-8").split("<script")[0])
    page.add_style_tag(path=str(WEB / "style.css"))
    for file in ("md.js", "app.js", "gallery.js"):
        page.add_script_tag(path=str(WEB / file))
    page.evaluate("""() => {
      document.querySelector('#view-chat').classList.add('on');
      window.EventSource = class {constructor(){window.stream=this} close() {}};
      window.historyRows = [];
      App.loadConvs = async () => {};
      App.api = async path => {
        if (path.endsWith('/opening')) return {
          conversation:{id:path.split('/')[2],messages:historyRows.slice()},artifacts:{}};
        if (path.endsWith('/messages')) return new Promise(r=>window.begin=r);
        if (path.includes('/stop?')) return new Promise(r=>{
          window.stopPath=path; window.finish=r;
        });
        return {items:[]};
      };
    }""")
    page.add_script_tag(path=str(WEB / "tabs.js"))
    page.add_script_tag(content=(WEB / "chat.js").read_text(encoding="utf-8").replace(
        'document.addEventListener("DOMContentLoaded", init);', 'init();'))
    page.evaluate("Chat.open('c')")
    page.locator("#chat-input").fill("旧问题")
    page.locator("#chat-send").click()
    stop = page.locator("#chat-stop")
    stop.click()
    assert stop.is_disabled() and "停止中" in stop.inner_text()
    page.evaluate("begin({run_id:'r1',assistant_message_id:'a1',user_message_id:'u1'})")
    assert page.evaluate("stopPath") == "/conversations/c/stop?run_id=r1"
    page.evaluate("finish({ok:true})")
    assert "本次回答已停止" in page.locator("#messages").inner_text()
    page.evaluate("Chat.open('other')")
    page.evaluate("""() => {
        historyRows.push({id:'u1',role:'user',content:'旧问题'},
          {id:'a1',role:'assistant',status:'stopped',content:''});
        return Chat.open('c');
    }""")
    assert "本次回答已停止" in page.locator("#messages").inner_text()
    page.locator("#chat-input").fill("新问题")
    page.locator("#chat-send").click()
    page.evaluate("begin({run_id:'r2',assistant_message_id:'a2',user_message_id:'u2'})")
    page.evaluate("""stream.onmessage({data:JSON.stringify({type:'message_done',
      run_id:'r1',message_id:'a1',status:'done',content:'旧结果'})})""")
    assert page.evaluate("App.S.running") and stop.is_enabled()
    assert "旧结果" not in page.locator("#messages").inner_text()
    page.evaluate("stopPath=null")
    stop.click()
    assert page.evaluate("stopPath") == "/conversations/c/stop?run_id=r2"
    page.evaluate("""stream.onmessage({data:JSON.stringify({type:'message_done',
      run_id:'r2',message_id:'a2',status:'stopped'})})""")
    assert not page.evaluate("App.S.running")
    page.locator("#chat-input").fill("切换前的问题")
    page.locator("#chat-send").click()
    stop.click()
    page.evaluate("Chat.open('other')")
    page.evaluate("begin({run_id:'r3',assistant_message_id:'a3',user_message_id:'u3'})")
    assert page.evaluate("stopPath") == "/conversations/c/stop?run_id=r3"
    assert page.evaluate("App.S.currentId") == "other"
    page.close()


def test_offline_screen_retry_button_actually_reopens(browser):
    """断网/超时后的「重新连接」必须真的重发 opening 请求，而不是拿回失败的旧 promise。

    2026-12-29 用户反馈：离线页出现后点按钮毫无反应（pendingOpen 一直留着上次失败的
    promise，open(id) 被去重挡掉，openInner 根本没再跑）。
    """
    page = browser.new_page(viewport={"width": 390, "height": 844})
    page.set_default_timeout(3000)
    page.set_content((WEB / "index.html").read_text(encoding="utf-8").split("<script")[0])
    page.add_style_tag(path=str(WEB / "style.css"))
    for file in ("md.js", "app.js", "gallery.js"):
        page.add_script_tag(path=str(WEB / file))
    page.evaluate("""() => {
      document.querySelector('#view-chat').classList.add('on');
      window.EventSource = class {close() {}};
      window.openingCalls = 0;
      window.failOpening = true;
      App.api = async path => {
        if (path.endsWith('/opening')) {
          window.openingCalls += 1;
          if (window.failOpening) {
            const e = new Error('连接超时');
            e.code = 'timeout';           // 与 App.api 超时/断网时的拒绝同形：没有 status
            throw e;
          }
          return {
            conversation: {id: path.split('/')[2], messages: [
              {id: 'm1', role: 'assistant', status: 'done', content: '欢迎回来'}
            ]},
            artifacts: {}
          };
        }
        return {items: []};
      };
    }""")
    page.add_script_tag(path=str(WEB / "tabs.js"))
    page.add_script_tag(content=(WEB / "chat.js").read_text(encoding="utf-8").replace(
        'document.addEventListener("DOMContentLoaded", init);', 'init();'))

    page.evaluate("Chat.open('c')")
    page.wait_for_selector("#chat-offline-retry")
    assert page.evaluate("openingCalls") == 1

    # 网络还没好时点重试也要真的重发一次请求（再失败就再展示离线页）
    page.locator("#chat-offline-retry").click()
    page.wait_for_function("window.openingCalls === 2")
    page.wait_for_selector("#chat-offline-retry")

    # 网络恢复后点重试，成功加载正文并收起离线页
    page.evaluate("window.failOpening = false")
    page.locator("#chat-offline-retry").click()
    page.wait_for_function("window.openingCalls === 3")
    page.wait_for_selector("#messages:has-text('欢迎回来')")
    assert page.locator("#chat-offline").count() == 0
    page.close()
