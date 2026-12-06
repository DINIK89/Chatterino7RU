// SPDX-License-Identifier: MIT

#pragma once

#include "util/RapidJsonSerializeQString.hpp"

#include <pajlada/settings/setting.hpp>
#include <QObject>
#include <QString>

#include <functional>
#include <optional>

class QTcpServer;
class QJsonObject;

namespace chatterino {

/// OAuth login for the official VK Video Live DevAPI
/// (https://dev.live.vkvideo.ru/docs/main/authorization).
///
/// The user registers an app at https://dev.live.vkvideo.ru/apps with the
/// redirect URI `http://localhost:47833/vk` and enters its Client ID and
/// Secret once.
class VkAuth : public QObject
{
public:
    static constexpr int PORT = 47833;
    static QString redirectUri();

    VkAuth();
    ~VkAuth() override;

    bool isLoggedIn() const;

    /// Called after login / logout / token change.
    std::function<void()> onChanged;

    /// Asks the API for the nickname of the logged in user.
    void fetchUserName(std::function<void(QString)> cb);
    QString clientId() const;
    QString clientSecret() const;
    void setCredentials(const QString &clientId, const QString &secret);
    void logout();

    /// Token copied from the site (Authorization: Bearer ...). Unofficial.
    QString manualToken() const;
    void setManualToken(const QString &token);

    /// Opens the browser, waits for the redirect and stores the tokens.
    /// `done` gets (success, message).
    void login(std::function<void(bool, QString)> done);

    /// Calls `cb` with a valid access token (refreshing if needed) or
    /// std::nullopt.
    void withToken(std::function<void(std::optional<QString>)> cb);

private:
    void changed();
    void exchange(const QByteArray &body,
                  std::function<void(bool, QString)> done);
    void storeTokens(const QJsonObject &obj);

    pajlada::Settings::Setting<QString> clientId_{"/vk/clientId", ""};
    pajlada::Settings::Setting<QString> clientSecret_{"/vk/clientSecret", ""};
    pajlada::Settings::Setting<QString> manualToken_{"/vk/manualToken", ""};
    pajlada::Settings::Setting<QString> accessToken_{"/vk/accessToken", ""};
    pajlada::Settings::Setting<QString> refreshToken_{"/vk/refreshToken", ""};
    pajlada::Settings::Setting<QString> expiresAt_{"/vk/expiresAt", "0"};

    QTcpServer *server_ = nullptr;
};

}  // namespace chatterino
