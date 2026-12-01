# Copyright 2018 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

'''Login with test account and display chart file using telemetry.'''

import argparse
import contextlib
import json
import logging
import os
import select
import signal
import sys
import tempfile
import time
# Set chart process preferred logging format before overridden by importing
# common package.
logging.basicConfig(
        level=logging.DEBUG,
        format='%(asctime)s - %(levelname)s - %(message)s')

# This sets up import paths for autotest.
sys.path.append('/usr/local/autotest/bin')
import common
from autotest_lib.client.bin import utils
from autotest_lib.client.common_lib.cros import chrome
from autotest_lib.client.cros.power import power_utils

DEFAULT_DISPLAY_LEVEL = 96.0


class Fifo:
    """Fifo to communicate with chart service."""

    FIFO_POLL_TIMEOUT_MS = 300

    def __init__(self):
        self._ready = False

    def __enter__(self):
        # Prepare fifo file.
        self._tmpdir = tempfile.mkdtemp(prefix='chart_fifo_', dir='/tmp')
        self._path = os.path.join(self._tmpdir, 'fifo')
        os.mkfifo(self._path)

        # Hook SIGINT signal to stop fifo.
        self._original_sig_handler = signal.getsignal(signal.SIGINT)

        def handler(a, b):
            signal.signal(signal.SIGINT, self._original_sig_handler)
            self._ready = False

        signal.signal(signal.SIGINT, handler)

        self._ready = True
        return self

    def __exit__(self, exc_type, exc_value, exc_traceback):
        signal.signal(signal.SIGINT, self._original_sig_handler)
        os.unlink(self._path)
        os.rmdir(self._tmpdir)

    def get_path(self):
        return self._path

    def read(self):
        """Read json format command from fifo."""
        while self._ready:
            with os.fdopen(os.open(self._path, os.O_RDONLY | os.O_NONBLOCK),
                           'r') as fd:
                p = select.poll()
                p.register(fd, select.POLLIN)
                if p.poll(self.FIFO_POLL_TIMEOUT_MS):
                    cmd = fd.read()
                    return json.loads(cmd)
        return None


@contextlib.contextmanager
def control_brightness():
    """Help to programmatically control the brightness.

    Returns:
      A function which can set brightness between [0.0, 100.0].
    """

    def set_brightness(display_level):
        utils.system('backlight_tool --set_brightness_percent=%s' %
                     display_level)
        logging.info('Set display brightness to %r', display_level)

    original_display_level = utils.system_output(
            'backlight_tool --get_brightness_percent')
    logging.info('Save original display brightness %r', original_display_level)
    # Killing powerd to prevent screen dimming is not reliable, as it could be
    # restarted when we're restarting the UI. Override the default powerd
    # settings instead for the duration of the script.
    # Some devices have ambient light sensors, which will auto adjust the
    # brightness, so set has_ambient_light_sensor to 0 to disable it.
    dim_ms = 0  # 0 means no limit
    prefs = {
            'disable_idle_suspend': 1,
            'ignore_external_policy': 1,
            'has_ambient_light_sensor': 0,
            'plugged_dim_ms': dim_ms,
            'plugged_off_ms': dim_ms,
            'plugged_suspend_ms': dim_ms,
            'unplugged_dim_ms': dim_ms,
            'unplugged_off_ms': dim_ms,
            'unplugged_suspend_ms': dim_ms
    }
    try:
        pref_change = power_utils.PowerPrefChanger(prefs)
    except FileExistsError:
        # Normally rebooting will remove this override if previous script
        # invocation was improperly terminated, but Camerabox chart tablets
        # aren't normally being rebooted.
        power_utils.PowerPrefChanger.finalize()
        pref_change = power_utils.PowerPrefChanger(prefs)

    # Wait until brightness is stable.
    previous_display_level = original_display_level
    start_time_sec = time.time()
    timeout_sec = 10
    while True:
        time.sleep(0.5)
        current_time = time.time()
        current_display_level = utils.system_output(
                'backlight_tool --get_brightness_percent')
        logging.info('Current birghtness %r', current_display_level)
        if (current_time - start_time_sec >= timeout_sec
                    or current_display_level == previous_display_level):
            break
        previous_display_level = current_display_level

    yield set_brightness

    set_brightness(original_display_level)


@contextlib.contextmanager
def control_display(cr):
    """Fix the display orientation instead of using gyro orientation."""
    board = utils.get_board()
    logging.info("Board:%s", board)
    if board == 'scarlet':
        DISPLAY_ORIENTATION = 90
    else:
        DISPLAY_ORIENTATION = 0

    ext = cr.autotest_ext
    if not ext:
        raise RuntimeError('Autotest extension not found')

    def set_rotation(display_id, rotation):
        ext.ExecuteJavaScript(
                """
                self.__set_rotation_result = null;
                chrome.system.display.setDisplayProperties(%(id)s,
                    {rotation: %(rotation)d}, () => {
                    if (chrome.runtime.lastError) {
                        console.error('Failed to set display rotation',
                            chrome.runtime.lastError);
                        self.__set_rotation_result =
                            'failure: ' + chrome.runtime.lastError.message;
                    } else {
                        self.__set_rotation_result = 'success';
                    }
                });
                """ % {
                        'id': json.dumps(display_id),
                        'rotation': rotation,
                })
        utils.wait_for_value(
                lambda: ext.EvaluateJavaScript(
                        'self.__set_rotation_result') is not None,
                expected_value=True)
        result = ext.EvaluateJavaScript('self.__set_rotation_result')
        if result != 'success':
            raise RuntimeError('Failed to set display rotation: %r' % result)

    logging.info('Set fullscreen.')
    ext.ExecuteJavaScript(
            """
            self.__fullscreen_result = null;
            chrome.windows.update(
                chrome.windows.WINDOW_ID_CURRENT,
                {state: 'fullscreen'},
                () => {
                    if (chrome.runtime.lastError) {
                        self.__fullscreen_result =
                            'failure: ' + chrome.runtime.lastError.message;
                    } else {
                        self.__fullscreen_result = 'success';
                    }
                });
            """)
    utils.wait_for_value(
            lambda: ext.EvaluateJavaScript(
                    'self.__fullscreen_result') is not None,
            expected_value=True)
    fullscreen_result = ext.EvaluateJavaScript('self.__fullscreen_result')
    if fullscreen_result != 'success':
        raise RuntimeError(
                'Failed to set fullscreen: %r' % fullscreen_result)

    logging.info('Fix screen rotation %d.', DISPLAY_ORIENTATION)
    ext.ExecuteJavaScript(
            """
            self.__display_info = null;
            chrome.system.display.getInfo((info) => {
                self.__display_info = info;
            });
            """)
    utils.wait_for_value(
            lambda: ext.EvaluateJavaScript('self.__display_info') is not None,
            expected_value=True)
    displays = ext.EvaluateJavaScript('self.__display_info')
    if not displays:
        raise RuntimeError('Failed to get display info')
    internal_display = next((d for d in displays if d['isInternal']), None)
    if internal_display is None:
        raise RuntimeError('Cannot find internal display')
    internal_display_id = internal_display['id']
    original_display_orientation = internal_display['rotation']
    set_rotation(internal_display_id, DISPLAY_ORIENTATION)
    yield
    set_rotation(internal_display_id, original_display_orientation)


def display(chart_path, display_level):
    """Display chart on device by using telemetry."""
    chart_path = os.path.abspath(chart_path)
    if os.path.isfile(chart_path):
        first_chart_name = os.path.basename(chart_path)
        chart_dir_path = os.path.dirname(chart_path)
    elif os.path.isdir(chart_path):
        first_chart_name = None
        chart_dir_path = chart_path
    else:
        assert False, 'chart_path %r not found.' % chart_path

    def show_chart(name):
        """Show image on chart base on file name"""
        filepath = os.path.join(chart_dir_path, name)
        logging.info('Display chart file of path %r.', filepath)
        tab = cr.browser.tabs[0]
        tab.Navigate(cr.browser.platform.http_server.UrlOf(filepath))
        tab.WaitForDocumentReadyStateToBeComplete()

    logging.info('Setup SIGINT listener for stop displaying.')

    with chrome.Chrome(
            autotest_ext=True,
            init_network_controller=True) as cr, \
            control_brightness() as set_brightness, \
            control_display(cr), \
            Fifo() as fifo:
        set_brightness(display_level)

        cr.browser.platform.SetHTTPServerDirectories(chart_dir_path)
        if first_chart_name is not None:
            show_chart(first_chart_name)

        logging.info('Chart is ready. Fifo: %s', fifo.get_path())
        # Flush the 'is ready' message for server test to sync with ready state.
        sys.stdout.flush()
        sys.stderr.flush()

        while True:
            cmd = fifo.read()
            if cmd is None:
                break
            new_chart_name = cmd.get('chart_name')
            if new_chart_name is not None:
                show_chart(new_chart_name)

            new_display_level = cmd.get('display_level')
            if new_display_level is not None:
                set_brightness(new_display_level)


if __name__ == '__main__':
    argparser = argparse.ArgumentParser(
            description='Display chart file on chrome by using telemetry.'
            ' Send SIGINT or keyboard interrupt to stop displaying.')
    argparser.add_argument(
            'chart_path',
            help='Path of displayed chart file'
            ' or the directory to put chart files for displaying in fifo mode.'
    )
    argparser.add_argument(
            '--display_level',
            type=float,
            default=DEFAULT_DISPLAY_LEVEL,
            help=
            'Set brightness as linearly-calculated percent in [0.0, 100.0].')

    args = argparser.parse_args()
    display(args.chart_path, args.display_level)
