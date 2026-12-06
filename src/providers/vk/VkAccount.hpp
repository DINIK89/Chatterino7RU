// SPDX-License-Identifier: MIT

#pragma once

#include "controllers/accounts/Account.hpp"

namespace chatterino {

/// The logged in VK Video Live user, shown in the accounts list.
class VkAccount : public Account
{
public:
    explicit VkAccount(const QString &name);

    QString toString() const override;
    void setName(const QString &name);

private:
    QString name_;
};

}  // namespace chatterino
