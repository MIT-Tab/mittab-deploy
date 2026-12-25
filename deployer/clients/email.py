from flask import render_template
from flask_mail import Message

from deployer.extensions import mail

__email = 'benmuschol@gmail.com'


def __send_email(subject, recipient, text_body, html_body):
    msg = Message(subject, sender=__email, recipients=[recipient])
    msg.body = text_body
    msg.html = html_body
    return mail.send(msg)


def send_confirmation(tournament, password):
    txt = render_template('mail/confirmation.txt',
                          tournament=tournament,
                          password=password)
    html = render_template('mail/confirmation.html',
                           tournament=tournament,
                           password=password)
    subject = 'Your MIT-Tab Tournament Has Been Created!'
    return __send_email(subject, tournament.email, txt, html)


def send_warning(tournament):
    txt = render_template('mail/warning.txt', tournament=tournament)
    html = render_template('mail/warning.html', tournament=tournament)
    subject = 'Your mit-tab tournament will be deleted soon!'
    return __send_email(subject, tournament.email, txt, html)


def send_notification(tournament_name):
    """
    Notify myself when tournaments are created so I'm not clueless
    """
    txt = 'Tournament: {}'.format(tournament_name)
    html = '<p>Tournament: {}</p>'.format(tournament_name)
    subject = 'A tournament has been created'
    return __send_email(subject, __email, txt, html)


def send_failure(tournament):
    txt = render_template('mail/failure.txt', tournament=tournament)
    html = render_template('mail/failure.html', tournament=tournament)
    subject = 'Your MIT-Tab tournament could not be launched'
    return __send_email(subject, tournament.email, txt, html)


def send_failure_notification(tournament):
    txt = render_template('mail/failure_notification.txt', tournament=tournament)
    subject = 'A tournament could not be launched: {}'.format(tournament.name)
    return __send_email(subject, __email, txt, None)
