// SPDX-License-Identifier: MIT

#pragma once

#include <QDialog>

class QLabel;
class QTimer;
class QWebEngineView;

namespace chatterino {

/// Shows live.vkvideo.ru in an embedded browser, lets the user log in and
/// picks up the access token the site itself uses for its API requests.
class VkLoginDialog : public QDialog
{
public:
    explicit VkLoginDialog(QWidget *parent = nullptr);

    QString token() const;

protected:
    void showEvent(QShowEvent *e) override;
    void hideEvent(QHideEvent *e) override;

private:
    void poll();

    QWebEngineView *view_;
    QLabel *status_;
    QTimer *timer_;
    QString token_;
};

}  // namespace chatterino
