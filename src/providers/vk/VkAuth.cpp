// SPDX-License-Identifier: MIT

#include "providers/vk/VkAuth.hpp"

#include "common/network/NetworkRequest.hpp"
#include "util/RapidJsonSerializeQString.hpp"
#include "common/network/NetworkResult.hpp"
#include "common/QLogging.hpp"

#include <QDateTime>
#include <QDesktopServices>
#include <QJsonArray>
#include <QJsonObject>
#include <QJsonValue>
#include <QTcpServer>
#include <QTcpSocket>
#include <QTimer>
#include <QUrl>
#include <QUrlQuery>
#include <QUuid>

using namespace Qt::Literals;

namespace chatterino {

namespace {

const QString TOKEN_URL = u"https://api.live.vkvideo.ru/oauth/server/token"_s;
const QString AUTH_URL = u"https://auth.live.vkvideo.ru/app/oauth2/authorize"_s;

QByteArray basicAuth(const QString &id, const QString &secret)
{
    return "Basic " + (id + u':' + secret).toUtf8().toBase64();
}

QByteArray pct(const QString &s)
{
    return QUrl::toPercentEncoding(s);
}

}  // namespace

QString VkAuth::redirectUri()
{
    return u"http://localhost:%1/vk"_s.arg(PORT);
}

VkAuth::VkAuth() = default;

VkAuth::~VkAuth() = default;

QString VkAuth::manualToken() const
{
    return this->manualToken_.getValue();
}

void VkAuth::setManualToken(const QString &token)
{
    auto t = token.trimmed();
    if (t.startsWith(u"Bearer ", Qt::CaseInsensitive))
    {
        t = t.mid(7).trimmed();
    }
    this->manualToken_ = t;
    this->changed();
}

void VkAuth::changed()
{
    if (this->onChanged)
    {
        this->onChanged();
    }
}

namespace {

QString findNick(const QJsonValue &v)
{
    if (v.isObject())
    {
        auto o = v.toObject();
        for (const auto *key : {"nick", "nickname", "displayName", "name"})
        {
            auto s = o.value(QLatin1String(key)).toString();
            if (!s.isEmpty())
            {
                return s;
            }
        }
        for (auto it = o.begin(); it != o.end(); ++it)
        {
            auto s = findNick(it.value());
            if (!s.isEmpty())
            {
                return s;
            }
        }
    }
    else if (v.isArray())
    {
        for (const auto &e : v.toArray())
        {
            auto s = findNick(e);
            if (!s.isEmpty())
            {
                return s;
            }
        }
    }
    return {};
}

}  // namespace

void VkAuth::fetchUserName(std::function<void(QString)> cb)
{
    this->withToken([cb](std::optional<QString> token) {
        if (!token)
        {
            cb({});
            return;
        }
        NetworkRequest(QUrl(u"https://api.live.vkvideo.ru/v1/user/current"_s))
            .header("Authorization", u"Bearer " + *token)
            .onSuccess([cb](const NetworkResult &res) {
                cb(findNick(res.parseJson()));
            })
            .onError([cb](const NetworkResult &) {
                cb({});
            })
            .execute();
    });
}

bool VkAuth::isLoggedIn() const
{
    return !this->manualToken_.getValue().isEmpty() || !this->refreshToken_.getValue().isEmpty() ||
           !this->accessToken_.getValue().isEmpty();
}

QString VkAuth::clientId() const
{
    return this->clientId_.getValue();
}

QString VkAuth::clientSecret() const
{
    return this->clientSecret_.getValue();
}

void VkAuth::setCredentials(const QString &clientId, const QString &secret)
{
    this->clientId_ = clientId.trimmed();
    this->clientSecret_ = secret.trimmed();
}

void VkAuth::logout()
{
    this->manualToken_ = QString();
    this->accessToken_ = QString();
    this->refreshToken_ = QString();
    this->expiresAt_ = u"0"_s;
    this->changed();
}

void VkAuth::storeTokens(const QJsonObject &obj)
{
    auto access = obj.value("access_token"_L1).toString();
    auto refresh = obj.value("refresh_token"_L1).toString();
    auto expiresIn = obj.value("expires_in"_L1).toVariant().toLongLong();
    this->accessToken_ = access;
    if (!refresh.isEmpty())
    {
        this->refreshToken_ = refresh;
    }
    this->expiresAt_ = QString::number(QDateTime::currentSecsSinceEpoch() +
                                       (expiresIn > 0 ? expiresIn : 3600));
    this->changed();
}

void VkAuth::exchange(const QByteArray &body,
                      std::function<void(bool, QString)> done)
{
    NetworkRequest(QUrl(TOKEN_URL), NetworkRequestType::Post)
        .header("Authorization",
                basicAuth(this->clientId(), this->clientSecret()))
        .header("Content-Type", "application/x-www-form-urlencoded")
        .payload(body)
        .onSuccess([this, done](const NetworkResult &res) {
            auto obj = res.parseJson();
            if (obj.value("access_token"_L1).toString().isEmpty())
            {
                done(false, u"VK did not return a token."_s);
                return;
            }
            this->storeTokens(obj);
            done(true, u"Logged in to VK Video."_s);
        })
        .onError([done](const NetworkResult &res) {
            auto obj = res.parseJson();
            auto desc = obj.value("error_description"_L1).toString();
            if (desc.isEmpty())
            {
                desc = res.formatError();
            }
            qCWarning(chatterinoVk) << "token request failed" << desc;
            done(false, u"Login failed: " + desc);
        })
        .execute();
}

void VkAuth::login(std::function<void(bool, QString)> done)
{
    if (this->clientId().isEmpty() || this->clientSecret().isEmpty())
    {
        done(false, u"Enter Client ID and Secret first."_s);
        return;
    }

    if (this->server_)
    {
        this->server_->close();
        this->server_->deleteLater();
        this->server_ = nullptr;
    }

    auto *server = new QTcpServer(this);
    this->server_ = server;
    if (!server->listen(QHostAddress::LocalHost, PORT))
    {
        server->deleteLater();
        this->server_ = nullptr;
        done(false, u"Port %1 is busy.\n"_s.arg(PORT));
        return;
    }

    auto state = QUuid::createUuid().toString(QUuid::WithoutBraces);

    // give up after 3 minutes
    QTimer::singleShot(180000, server, [this, server, done] {
        if (this->server_ == server)
        {
            server->close();
            server->deleteLater();
            this->server_ = nullptr;
            done(false, u"Login timed out."_s);
        }
    });

    QObject::connect(server, &QTcpServer::newConnection, this, [=, this] {
        auto *sock = server->nextPendingConnection();
        if (!sock)
        {
            return;
        }
        QObject::connect(sock, &QTcpSocket::readyRead, this, [=, this] {
            auto request = sock->readAll();
            auto line = request.left(request.indexOf('\r'));
            auto parts = line.split(' ');
            if (parts.size() < 2)
            {
                return;
            }
            QUrl url(u"http://localhost"_s + QString::fromUtf8(parts[1]));
            if (url.path() != u"/vk")
            {
                sock->write("HTTP/1.1 404 Not Found\r\n\r\n");
                sock->disconnectFromHost();
                return;
            }
            QUrlQuery q(url);
            auto code = q.queryItemValue(u"code"_s);
            auto gotState = q.queryItemValue(u"state"_s);
            bool ok = !code.isEmpty() && gotState == state;

            QByteArray html =
                ok ? "Done! You can close this tab and return to Chatterino."
                   : "Login failed. Return to Chatterino and try again.";
            sock->write("HTTP/1.1 200 OK\r\nContent-Type: text/plain; "
                        "charset=utf-8\r\nConnection: close\r\n\r\n" +
                        html);
            sock->disconnectFromHost();

            if (this->server_ == server)
            {
                server->close();
                server->deleteLater();
                this->server_ = nullptr;
            }

            if (!ok)
            {
                done(false, u"VK did not return a code."_s);
                return;
            }
            this->exchange("grant_type=authorization_code&code=" + pct(code) +
                               "&redirect_uri=" + pct(redirectUri()),
                           done);
        });
    });

    QUrl auth(AUTH_URL);
    QUrlQuery q;
    q.addQueryItem(u"client_id"_s, this->clientId());
    q.addQueryItem(u"redirect_uri"_s, redirectUri());
    q.addQueryItem(u"response_type"_s, u"code"_s);
    q.addQueryItem(u"scope"_s, u"chat:message:send"_s);
    q.addQueryItem(u"state"_s, state);
    auth.setQuery(q);
    QDesktopServices::openUrl(auth);
}

void VkAuth::withToken(std::function<void(std::optional<QString>)> cb)
{
    auto now = QDateTime::currentSecsSinceEpoch();
    auto access = this->accessToken_.getValue();
    if (!access.isEmpty() && now + 60 < this->expiresAt_.getValue().toLongLong())
    {
        cb(access);
        return;
    }

    auto refresh = this->refreshToken_.getValue();
    if (refresh.isEmpty())
    {
        // maybe a non-expiring token; try it as is
        cb(access.isEmpty() ? std::nullopt : std::optional<QString>(access));
        return;
    }

    this->exchange("grant_type=refresh_token&refresh_token=" + pct(refresh) +
                       "&redirect_uri=" + pct(redirectUri()),
                   [this, cb](bool ok, const QString &) {
                       if (!ok)
                       {
                           cb(std::nullopt);
                           return;
                       }
                       cb(this->accessToken_.getValue());
                   });
}

}  // namespace chatterino
