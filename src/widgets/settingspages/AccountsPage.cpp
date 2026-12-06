// SPDX-FileCopyrightText: 2018 Contributors to Chatterino <https://chatterino.com>
//
// SPDX-License-Identifier: MIT

#include "widgets/settingspages/AccountsPage.hpp"

#include "Application.hpp"
#include "controllers/accounts/AccountController.hpp"
#include "controllers/accounts/AccountModel.hpp"
#include "providers/twitch/TwitchCommon.hpp"
#include "providers/vk/VkAuth.hpp"
#include "providers/vk/VkChatServer.hpp"
#include "util/LayoutCreator.hpp"
#include "widgets/dialogs/LoginDialog.hpp"
#include "widgets/helper/EditableModelView.hpp"

#include <QDialogButtonBox>
#include <QHBoxLayout>
#include <QHeaderView>
#include <QLabel>
#include <QPointer>
#include <QPushButton>
#include <QTableView>
#include <QVBoxLayout>

#include <algorithm>

namespace chatterino {

AccountsPage::AccountsPage()
{
    auto *app = getApp();

    LayoutCreator<AccountsPage> layoutCreator(this);
    auto layout = layoutCreator.emplace<QVBoxLayout>().withoutMargin();

    EditableModelView *view =
        layout
            .emplace<EditableModelView>(
                app->getAccounts()->createModel(nullptr), false)
            .getElement();

    view->getTableView()->horizontalHeader()->setVisible(false);
    view->getTableView()->horizontalHeader()->setStretchLastSection(true);

    // VK Video account (kept outside of the account list model)
    auto *vkRow = new QWidget;
    auto *vkLayout = new QHBoxLayout(vkRow);
    vkLayout->setContentsMargins(0, 0, 0, 0);
    auto *vkLabel = new QLabel;
    auto *vkLogout = new QPushButton("Log out");
    vkLayout->addWidget(vkLabel, 1);
    vkLayout->addWidget(vkLogout);
    layout->addWidget(vkRow);

    auto refreshVk = [vkLabel = QPointer<QLabel>(vkLabel),
                      vkLogout = QPointer<QPushButton>(vkLogout)] {
        auto &auth = getApp()->getVkChatServer()->auth();
        bool in = auth.isLoggedIn();
        if (vkLabel)
        {
            vkLabel->setText(in ? "VK Video: logged in"
                                : "VK Video: not logged in (Add -> VK Video)");
        }
        if (vkLogout)
        {
            vkLogout->setVisible(in);
        }
    };
    refreshVk();
    QObject::connect(vkLogout, &QPushButton::clicked, this, [refreshVk] {
        getApp()->getVkChatServer()->auth().logout();
        refreshVk();
    });

    // We can safely ignore this signal connection since we own the view
    std::ignore = view->addButtonPressed.connect([this, refreshVk] {
        LoginDialog d(this);
        d.exec();
        refreshVk();
    });

    view->getTableView()->setStyleSheet("background: #333");

    //    auto buttons = layout.emplace<QDialogButtonBox>();
    //    {
    //        this->addButton = buttons->addButton("Add",
    //        QDialogButtonBox::YesRole); this->removeButton =
    //        buttons->addButton("Remove", QDialogButtonBox::NoRole);
    //    }

    //    layout.emplace<AccountSwitchWidget>(this).assign(&this->accSwitchWidget);

    // ----
    //    QObject::connect(this->addButton, &QPushButton::clicked, []() {
    //        static auto loginWidget = new LoginWidget();
    //        loginWidget->show();
    //    });

    //    QObject::connect(this->removeButton, &QPushButton::clicked, [this] {
    //        auto selectedUser = this->accSwitchWidget->currentItem()->text();
    //        if (selectedUser == ANONYMOUS_USERNAME_LABEL) {
    //            // Do nothing
    //            return;
    //        }

    //        getApp()->getAccounts()->Twitch.removeUser(selectedUser);
    //    });
}

}  // namespace chatterino
