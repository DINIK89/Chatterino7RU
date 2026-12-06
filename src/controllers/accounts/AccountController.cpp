// SPDX-FileCopyrightText: 2018 Contributors to Chatterino <https://chatterino.com>
//
// SPDX-License-Identifier: MIT

#include "controllers/accounts/AccountController.hpp"

#include "controllers/accounts/Account.hpp"
#include "controllers/accounts/AccountModel.hpp"
#include "Application.hpp"
#include "providers/kick/KickAccount.hpp"
#include "providers/vk/VkAccount.hpp"
#include "providers/vk/VkChatServer.hpp"
#include "providers/twitch/TwitchAccount.hpp"
#include "util/SharedPtrElementLess.hpp"

namespace chatterino {

using namespace Qt::Literals;

AccountController::AccountController()
    : accounts_(SharedPtrElementLess<Account>{})
{
    // These signal connections can safely be ignored since the twitch object
    // will always be destroyed before the AccountController
    std::ignore =
        this->twitch.accounts.itemInserted.connect([this](const auto &args) {
            this->accounts_.insert(args.item);
        });

    std::ignore =
        this->twitch.accounts.itemRemoved.connect([this](const auto &args) {
            if (args.caller != this)
            {
                this->accounts_.removeFirstMatching(
                    [&](const auto &item) {
                        return item == args.item;
                    },
                    this);
            }
        });

    std::ignore =
        this->kick.accounts.itemInserted.connect([this](const auto &args) {
            this->accounts_.insert(args.item);
        });

    std::ignore =
        this->kick.accounts.itemRemoved.connect([this](const auto &args) {
            if (args.caller != this)
            {
                this->accounts_.removeFirstMatching(
                    [&](const auto &item) {
                        return item == args.item;
                    },
                    this);
            }
        });

    std::ignore = this->accounts_.itemRemoved.connect([this](const auto &args) {
        switch (args.item->getProviderId())
        {
            case ProviderId::Twitch: {
                if (args.caller != this)
                {
                    this->twitch.accounts.removeFirstMatching(
                        [&](const auto &item) {
                            return item == args.item;
                        },
                        this);
                }
            }
            break;
            case ProviderId::Kick: {
                if (args.caller != this)
                {
                    this->kick.accounts.removeFirstMatching(
                        [&](const auto &item) {
                            return item == args.item;
                        },
                        this);
                }
            }
            break;
            case ProviderId::Vk: {
                if (args.caller != this)
                {
                    this->vkAccount_.reset();
                    getApp()->getVkChatServer()->auth().logout();
                }
            }
            break;
        }
    });
}

void AccountController::syncVkAccount()
{
    auto &auth = getApp()->getVkChatServer()->auth();
    if (!auth.isLoggedIn())
    {
        if (this->vkAccount_)
        {
            auto acc = std::move(this->vkAccount_);
            this->vkAccount_.reset();
            this->accounts_.removeFirstMatching(
                [&](const auto &item) {
                    return item == acc;
                },
                this);
        }
        return;
    }

    if (this->vkAccount_)
    {
        return;
    }
    this->vkAccount_ = std::make_shared<VkAccount>(u"VK Video"_s);
    this->accounts_.insert(this->vkAccount_);

    auth.fetchUserName([this](QString name) {
        if (name.isEmpty() || !this->vkAccount_)
        {
            return;
        }
        // re-insert so that the list shows the nickname
        auto acc = std::move(this->vkAccount_);
        this->accounts_.removeFirstMatching(
            [&](const auto &item) {
                return item == acc;
            },
            this);
        this->vkAccount_ = std::make_shared<VkAccount>(name);
        this->accounts_.insert(this->vkAccount_);
    });
}

void AccountController::load()
{
    this->twitch.load();
    this->kick.load();

    auto &vkAuth = getApp()->getVkChatServer()->auth();
    vkAuth.onChanged = [this] {
        this->syncVkAccount();
    };
    this->syncVkAccount();
}

AccountModel *AccountController::createModel(QObject *parent)
{
    AccountModel *model = new AccountModel(parent);

    model->initialize(&this->accounts_);
    return model;
}

}  // namespace chatterino
