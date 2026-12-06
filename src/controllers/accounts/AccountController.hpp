// SPDX-FileCopyrightText: 2018 Contributors to Chatterino <https://chatterino.com>
//
// SPDX-License-Identifier: MIT

#pragma once

#include "common/SignalVector.hpp"
#include "providers/kick/KickAccountManager.hpp"
#include "providers/twitch/TwitchAccountManager.hpp"

#include <QObject>

namespace chatterino {

class Account;
class Settings;
class Paths;

class AccountModel;

class AccountController final
{
public:
    AccountController();

    AccountModel *createModel(QObject *parent);

    /**
     * Load current user & send off a signal to subscribers about any potential changes
     */
    void load();

    /// Adds / removes the VK Video entry according to the VK login state.
    void syncVkAccount();

    TwitchAccountManager twitch;
    KickAccountManager kick;

private:
    SignalVector<std::shared_ptr<Account>> accounts_;
    std::shared_ptr<Account> vkAccount_;
};

}  // namespace chatterino
