// SPDX-License-Identifier: MIT

#include "providers/vk/VkAccount.hpp"

namespace chatterino {

VkAccount::VkAccount(const QString &name)
    : Account(ProviderId::Vk)
    , name_(name)
{
}

QString VkAccount::toString() const
{
    return this->name_;
}

void VkAccount::setName(const QString &name)
{
    this->name_ = name;
}

}  // namespace chatterino
