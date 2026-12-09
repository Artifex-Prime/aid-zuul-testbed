# Copyright 2019 BMW Group
# Copyright 2021 Acme Gating, LLC
#
# Licensed under the Apache License, Version 2.0 (the "License"); you may
# not use this file except in compliance with the License. You may obtain
# a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
# WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
# License for the specific language governing permissions and limitations
# under the License.

# Unmodified Zuul 14.3.0 get_annotated_logger, EventIdLogAdapter and MultiLineFormatter
# (https://opendev.org/zuul/zuul/src/tag/14.3.0/zuul/lib/logutil.py), and the default server logging configuration
# a foreground scheduler without log_config applies (zuul/ansible/logconfig.py, _DEFAULT_SERVER_LOGGING_CONFIG; the
# formatter's class names the copy here).
import logging


def get_annotated_logger(logger, event=None, *, build=None, request=None,
                         upload=None, iba=None):
    # Note(tobiash): When running with python 3.5 log adapters cannot be
    # stacked. We need to detect this case and modify the original one.
    if isinstance(logger, EventIdLogAdapter):
        extra = logger.extra
    else:
        extra = {}

    if event is not None:
        if hasattr(event, 'zuul_event_id'):
            extra['event_id'] = event.zuul_event_id
        else:
            extra['event_id'] = event

    if build is not None:
        extra['build'] = build

    if request is not None:
        extra['request'] = request

    if upload is not None:
        extra['image_upload'] = upload

    if iba is not None:
        extra['image_build_artifact'] = iba

    if isinstance(logger, EventIdLogAdapter):
        return logger

    return EventIdLogAdapter(logger, extra)


class EventIdLogAdapter(logging.LoggerAdapter):
    def process(self, msg, kwargs):
        msg, kwargs = super().process(msg, kwargs)
        extra = kwargs.get('extra', {})
        new_msg = []

        event_id = extra.get('event_id')
        if event_id is not None:
            new_msg.append('[e: %s]' % event_id)
        build = extra.get('build')
        if build is not None:
            new_msg.append('[build: %s]' % build)
        request = extra.get('request')
        if request is not None:
            new_msg.append('[req: %s]' % request)
        upload = extra.get('image_upload')
        if upload is not None:
            new_msg.append('[upload: %s]' % upload)
        iba = extra.get('image_build_artifact')
        if iba is not None:
            new_msg.append('[iba: %s]' % iba)

        new_msg.append(msg)
        msg = ' '.join(new_msg)
        return msg, kwargs

    def addHandler(self, *args, **kw):
        return self.logger.addHandler(*args, **kw)


class MultiLineFormatter(logging.Formatter):
    def format(self, record):
        rec = super().format(record)
        ret = []
        # Save the existing message and re-use this record object to
        # format each line.
        saved_msg = record.message
        for i, line in enumerate(rec.split('\n')):
            if i:
                record.message = '  ' + line
                ret.append(self.formatMessage(record))
            else:
                ret.append(line)
        # Restore the message
        record.message = saved_msg
        return '\n'.join(ret)


_DEFAULT_SERVER_LOGGING_CONFIG = {
    'version': 1,
    'formatters': {
        'simple': {
            '()': MultiLineFormatter,
            'format': '%(asctime)s %(levelname)s %(name)s: %(message)s'
        },
    },
    'handlers': {
        'console': {
            # Used for printing to stdout
            'class': 'logging.StreamHandler',
            'stream': 'ext://sys.stdout',
            'level': 'INFO',
            'formatter': 'simple',
        },
    },
    'loggers': {
        'zuul': {
            'handlers': ['console'],
            'level': 'INFO',
        },
        'zuul.GerritConnection.io': {
            'handlers': ['console'],
            'level': 'WARN',
        },
        'sqlalchemy.engine': {
            'handlers': ['console'],
            'level': 'WARN',
        },
        'gerrit': {
            'handlers': ['console'],
            'level': 'INFO',
        },
        'alembic.runtime.migration': {
            'handlers': ['console'],
            'level': 'INFO',
        },
        'alembic': {
            'handlers': ['console'],
            'level': 'WARN',
        },
        'cachecontrol': {
            'handlers': ['console'],
            'level': 'INFO',
        },
        'cherrypy': {
            'handlers': ['console'],
            'level': 'WARN',
        },
        'paramiko.transport': {
            'handlers': ['console'],
            'level': 'CRITICAL',
        },
        'keystoneauth': {
            'handlers': ['console'],
            'level': 'WARNING',
        },
    },
    'root': {'handlers': []},
}
