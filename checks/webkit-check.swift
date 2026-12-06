// Loads the page in WebKit, the engine iPhone Safari uses, at iPhone width; checks it and saves a picture.
// Run by page-check.js on a Mac, or alone: swift checks/webkit-check.swift <page url> <picture.png>
// Exits 1 if any check fails.
import Cocoa
import WebKit

let url = URL(string: CommandLine.arguments[1])!
let out = CommandLine.arguments[2]
let app = NSApplication.shared
let config = WKWebViewConfiguration()
// Catch errors, including three.js's shader errors (console.error). A timer stands in for animation frames,
// which WebKit withholds from a window it doesn't count as on screen.
let errors = WKUserScript(source: "window.__errs=[];addEventListener('error',e=>__errs.push(String(e.message)));addEventListener('unhandledrejection',e=>__errs.push('rejection: '+String(e.reason)));const ce=console.error;console.error=(...a)=>{__errs.push(a.map(String).join(' ').slice(0,300));ce(...a)};window.requestAnimationFrame=(f)=>setTimeout(()=>f(performance.now()),16);", injectionTime: .atDocumentStart, forMainFrameOnly: true)
config.userContentController.addUserScript(errors)
// CSS transitions freeze in such a window too, which would leave the spiral at its starting opacity of 0.
let still = WKUserScript(source: "const st=document.createElement('style');st.textContent='*{transition:none!important}';document.head.appendChild(st);", injectionTime: .atDocumentEnd, forMainFrameOnly: true)
config.userContentController.addUserScript(still)
let web = WKWebView(frame: NSRect(x: 0, y: 0, width: 393, height: 852), configuration: config)
web.customUserAgent = "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1"
// On screen but all but invisible: a window WebKit thinks is hidden gets no animation frames, so nothing would draw.
let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 393, height: 852), styleMask: [.borderless], backing: .buffered, defer: false)
window.contentView = web
window.alphaValue = 0.02
window.level = .floating
window.ignoresMouseEvents = true
window.orderFrontRegardless()
web.load(URLRequest(url: url))

let checks = """
(() => {
  const lines = [], ok = (name, pass, info) => lines.push((pass ? 'ok   ' : 'FAIL ') + 'webkit iPhone: ' + name + (pass ? '' : '  -> ' + info));
  const st = document.querySelector('#stage'), coil = document.querySelector('#coil'), num = document.querySelector('#wk-num');
  if (!st || !num) { ok('the page loads', false, document.title || 'no page'); return lines.join('\\n'); }
  const errs = window.__errs || [], fig = num.getAttribute('aria-label') || '';
  const shown = [...document.querySelectorAll('#coil-hours span')].filter((s) => +s.style.opacity > 0.5).length;
  ok('no errors', errs.length === 0, errs.join(' | '));
  ok('the spiral is drawn', st.classList.contains('coil-ready') && st.offsetHeight > 200 && coil.width > 0, st.className + ', ' + st.offsetHeight + 'px');
  ok('page stays 393px wide', innerWidth === 393 && document.documentElement.scrollWidth <= innerWidth, innerWidth + ' / ' + document.documentElement.scrollWidth);
  ok('the week figure is filled in', /^\\$/.test(fig), fig);
  ok('hour labels placed', shown >= 2, shown + ' shown');
  ok('starts at the top', scrollY === 0, scrollY);
  return lines.join('\\n');
})()
"""

func report() {
  web.evaluateJavaScript(checks) { result, error in
    let text = (result as? String) ?? "FAIL webkit iPhone: the checks did not run  -> \(String(describing: error))"
    print(text)
    web.takeSnapshot(with: nil) { image, _ in
      if let tiff = image?.tiffRepresentation, let rep = NSBitmapImageRep(data: tiff), let png = rep.representation(using: .png, properties: [:]) {
        try? png.write(to: URL(fileURLWithPath: out))
      }
      exit(text.contains("FAIL ") ? 1 : 0)
    }
  }
}
DispatchQueue.main.asyncAfter(deadline: .now() + 7) { report() }
DispatchQueue.main.asyncAfter(deadline: .now() + 25) { print("FAIL webkit iPhone: timed out"); exit(1) }
app.run()
