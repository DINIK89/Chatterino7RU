// SPDX-License-Identifier: MIT

#include "widgets/dialogs/VkLoginPage.hpp"

#include "Application.hpp"
#include "providers/vk/VkAuth.hpp"
#include "providers/vk/VkChatServer.hpp"

#ifdef CHATTERINO_HAVE_WEBENGINE
#    include "providers/vk/VkLoginDialog.hpp"
#endif

#include <QHBoxLayout>
#include <QLabel>
#include <QLineEdit>
#include <QPointer>
#include <QPushButton>
#include <QVBoxLayout>

namespace chatterino {

VkLoginPage::VkLoginPage()
{
    auto *layout = new QVBoxLayout(this);

    auto &vkAuth = getApp()->getVkChatServer()->auth();
    auto *siteStatus = new QLabel(vkAuth.isLoggedIn()
                                  ? "Logged in to VK Video."
                                  : "Not logged in to VK Video.");
    layout->addWidget(siteStatus);
#ifdef CHATTERINO_HAVE_WEBENGINE
    auto *siteLogin = new QPushButton("Log in via live.vkvideo.ru site");
    QObject::connect(siteLogin, &QPushButton::clicked, this, [this, siteStatus] {
        // the dialog (and its web view) is created once and only hidden
        // afterwards: destroying QtWebEngine views makes the app hang
        static VkLoginDialog *dlg = new VkLoginDialog(nullptr);
        if (dlg->exec() == QDialog::Accepted && !dlg->token().isEmpty())
        {
            getApp()->getVkChatServer()->auth().setManualToken(dlg->token());
            siteStatus->setText("Logged in to VK Video (token saved).");
        }
    });
    layout->addWidget(siteLogin);
#endif

    auto *tokenLabel = new QLabel(
        "<b>Option 1: token from the site (no app needed)</b><br>Log in "
        "at live.vkvideo.ru, press F12 -> Network, send a chat message, "
        "open the <i>message</i> POST request and copy the "
        "<i>Authorization</i> header value:");
    tokenLabel->setWordWrap(true);
    layout->addWidget(tokenLabel);
    auto *tokenEdit = new QLineEdit(vkAuth.manualToken());
    tokenEdit->setPlaceholderText("Bearer ... (token)");
    tokenEdit->setEchoMode(QLineEdit::Password);
    layout->addWidget(tokenEdit);
    auto *tokenSave = new QPushButton("Save token");
    layout->addWidget(tokenSave);
    QObject::connect(tokenSave, &QPushButton::clicked, this,
                     [tokenEdit] {
                         getApp()->getVkChatServer()->auth().setManualToken(
                             tokenEdit->text());
                     });

    auto *loginLabel = new QLabel(
        "<b>Option 2: official app login</b><br>Create an app at "
        "<a href=\"https://dev.live.vkvideo.ru/apps\">"
        "dev.live.vkvideo.ru/apps</a> with redirect URI<br><b>" +
        VkAuth::redirectUri() +
        "</b> and the chat message permission, then enter its data:");
    loginLabel->setWordWrap(true);
    loginLabel->setOpenExternalLinks(true);
    layout->addWidget(loginLabel);

    auto *idEdit = new QLineEdit(vkAuth.clientId());
    idEdit->setPlaceholderText("Client ID");
    layout->addWidget(idEdit);
    auto *secretEdit = new QLineEdit(vkAuth.clientSecret());
    secretEdit->setPlaceholderText("Client Secret");
    secretEdit->setEchoMode(QLineEdit::Password);
    layout->addWidget(secretEdit);

    auto *status = new QLabel(vkAuth.isLoggedIn() ? "Logged in."
                                                  : "Not logged in.");
    status->setWordWrap(true);
    layout->addWidget(status);

    auto *buttons = new QHBoxLayout;
    auto *loginButton = new QPushButton("Log in");
    auto *logoutButton = new QPushButton("Log out");
    buttons->addWidget(loginButton);
    buttons->addWidget(logoutButton);
    buttons->addStretch(1);
    layout->addLayout(buttons);

    QObject::connect(
        loginButton, &QPushButton::clicked, this,
        [idEdit, secretEdit, status = QPointer<QLabel>(status)] {
            auto &auth = getApp()->getVkChatServer()->auth();
            auth.setCredentials(idEdit->text(), secretEdit->text());
            status->setText("Waiting for login in the browser...");
            auth.login([status](bool, const QString &msg) {
                if (status)
                {
                    status->setText(msg);
                }
            });
        });
    QObject::connect(logoutButton, &QPushButton::clicked, this,
                     [status = QPointer<QLabel>(status)] {
                         getApp()->getVkChatServer()->auth().logout();
                         status->setText("Not logged in.");
                     });


    layout->addStretch(1);
}

}  // namespace chatterino
