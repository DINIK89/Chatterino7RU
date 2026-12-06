// SPDX-License-Identifier: MIT

#include "providers/vk/VkLoginDialog.hpp"

#include <QApplication>
#include <QHBoxLayout>
#include <QLabel>
#include <QPointer>
#include <QPushButton>
#include <QTimer>
#include <QVBoxLayout>
#include <QWebEnginePage>
#include <QWebEngineProfile>
#include <QWebEngineScript>
#include <QWebEngineScriptCollection>
#include <QWebEngineView>

using namespace Qt::Literals;

namespace chatterino {

namespace {

// Remembers the Authorization header of the site's own API requests.
const QString HOOK_SCRIPT = uR"JS(
(function () {
  if (window.__vkTokHook) return;
  window.__vkTokHook = 1;
  function cap(url, v) {
    try {
      if (typeof v !== 'string') return;
      if (String(url).indexOf('live.vkvideo.ru') < 0) return;
      if (!/^Bearer\s+\S{20,}/i.test(v)) return;
      localStorage.setItem('__dinikVkTok', v.replace(/^Bearer\s+/i, ''));
    } catch (e) {}
  }
  var of = window.fetch;
  window.fetch = function (i, o) {
    try {
      var url = (i && i.url) || i;
      var h = (o && o.headers) || (i && i.headers);
      if (h) {
        if (typeof h.get === 'function') cap(url, h.get('Authorization'));
        else cap(url, h['Authorization'] || h['authorization']);
      }
    } catch (e) {}
    return of.apply(this, arguments);
  };
  var op = XMLHttpRequest.prototype.open;
  XMLHttpRequest.prototype.open = function (m, u) {
    this.__u = u;
    return op.apply(this, arguments);
  };
  var sh = XMLHttpRequest.prototype.setRequestHeader;
  XMLHttpRequest.prototype.setRequestHeader = function (k, v) {
    if (/^authorization$/i.test(k)) cap(this.__u, v);
    return sh.apply(this, arguments);
  };
})();
)JS"_s;

QWebEngineProfile *sharedProfile()
{
    // lives for the whole run: destroying a profile while pages still exist
    // makes QtWebEngine hang
    static auto *profile = new QWebEngineProfile(u"dinik-vk"_s, qApp);
    return profile;
}

/// Page that supports popups (the VK ID login opens one).
class VkWebPage : public QWebEnginePage
{
public:
    VkWebPage(QWebEngineProfile *profile, QObject *parent)
        : QWebEnginePage(profile, parent)
    {
    }

protected:
    QWebEnginePage *createWindow(WebWindowType /*type*/) override
    {
        auto *dlg = new QDialog(QApplication::activeWindow());
        dlg->setWindowTitle(u"VK Video login"_s);
        dlg->resize(480, 640);
        auto *lay = new QVBoxLayout(dlg);
        lay->setContentsMargins(0, 0, 0, 0);
        auto *view = new QWebEngineView(dlg);
        auto *page = new VkWebPage(this->profile(), view);
        view->setPage(page);
        lay->addWidget(view);
        // never destroy a web view from inside its own signal: hide only
        QObject::connect(page, &QWebEnginePage::windowCloseRequested, dlg,
                         &QWidget::hide);
        dlg->show();
        return page;
    }
};

}  // namespace

VkLoginDialog::VkLoginDialog(QWidget *parent)
    : QDialog(parent)
    , view_(new QWebEngineView(this))
    , status_(new QLabel(this))
    , timer_(new QTimer(this))
{
    this->setWindowTitle(u"VK Video login"_s);
    this->resize(520, 760);

    auto *page = new VkWebPage(sharedProfile(), this->view_);
    this->view_->setPage(page);

    QWebEngineScript script;
    script.setName(u"vkTokHook"_s);
    script.setSourceCode(HOOK_SCRIPT);
    script.setInjectionPoint(QWebEngineScript::DocumentCreation);
    script.setWorldId(QWebEngineScript::MainWorld);
    script.setRunsOnSubFrames(false);
    page->scripts().insert(script);

    this->status_->setWordWrap(true);
    this->status_->setText(
        u"Log in to your VK Video account in the window below, then wait "
        u"until this line says the token was found."_s);

    auto *save = new QPushButton(u"Save and close"_s, this);
    save->setEnabled(false);
    auto *cancel = new QPushButton(u"Cancel"_s, this);
    auto *buttons = new QHBoxLayout;
    buttons->addStretch(1);
    buttons->addWidget(save);
    buttons->addWidget(cancel);

    auto *layout = new QVBoxLayout(this);
    layout->addWidget(this->status_);
    layout->addWidget(this->view_, 1);
    layout->addLayout(buttons);

    QObject::connect(save, &QPushButton::clicked, this, &QDialog::accept);
    QObject::connect(cancel, &QPushButton::clicked, this, &QDialog::reject);
    QObject::connect(this->timer_, &QTimer::timeout, this,
                     [this, save] {
                         this->poll();
                         save->setEnabled(!this->token_.isEmpty());
                     });

    this->view_->load(QUrl(u"https://live.vkvideo.ru/"_s));
}

void VkLoginDialog::showEvent(QShowEvent *e)
{
    QDialog::showEvent(e);
    this->token_.clear();
    this->timer_->start(1000);
}

void VkLoginDialog::hideEvent(QHideEvent *e)
{
    QDialog::hideEvent(e);
    this->timer_->stop();
}

QString VkLoginDialog::token() const
{
    return this->token_;
}

void VkLoginDialog::poll()
{
    this->view_->page()->runJavaScript(
        u"localStorage.getItem('__dinikVkTok') || ''"_s,
        [self = QPointer<VkLoginDialog>(this)](const QVariant &v) {
            if (!self)
            {
                return;
            }
            auto t = v.toString();
            if (t.isEmpty() || t == self->token_)
            {
                return;
            }
            self->token_ = t;
            self->status_->setText(
                u"Token found. Make sure you are logged in, then press "
                u"\"Save and close\"."_s);
        });
}

}  // namespace chatterino
