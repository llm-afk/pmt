"""产线桌面入口：python -m scripts.factory_test.gui。"""
import importlib.util
import os
import platform
from pathlib import Path
import queue
import sys
import threading
import json
import time
from datetime import datetime
import tkinter as tk
from tkinter import ttk, messagebox, simpledialog, filedialog
from dataclasses import asdict, replace
from contextlib import redirect_stdout, redirect_stderr

from .station_config import (StationConfig, MATERIALS, JOINT_NODE_IDS,
                             hardware_input_value, material_options, load_config, save_config, state_root,
                             compare_incoming_sn, READINESS_LABELS)
from .station import StationRunner, PresenceLatch, STEPS, completed_on_station
from .measurements.console import WindowConsole
from .maintenance import Maintenance, MotorAbsent, MultipleMotors, MotorIdentityUnreadable
from .device_status import AdapterHandshake, DeviceHealth, AdapterMonitor, ConnectionCheck, inventory_status
from .diagnostics import DiagnosticLogs, log_scope, log_event, error_details, LOCAL_TIME, unconfirmed_cleanup_notes
from .service_credentials import CredentialStore, CredentialStoreError, FIELDS as SECRET_FIELDS
from tkinter.scrolledtext import ScrolledText

from motor_platform import Canable
from motor_platform.runtime import MOTOR_FEEDBACK_TIMEOUT_S

ROOT = Path(__file__).resolve().parents[2]
PYTHON_DEPENDENCIES = {
    'serial': 'pyserial>=3.5,<4',
    'reportlab': 'reportlab>=4,<5',
    'fitz': 'PyMuPDF>=1.24,<2',
    'oss2': 'oss2>=2.19,<3',
    'requests': 'requests>=2.32,<3',
}
GUI_EVENT_LIMIT = 128
GUI_EVENT_BUDGET_S = .010


class EventWriter:
    def __init__(self, events, target=None, level='INFO'):
        self.events, self.target, self.level = events, target, level
        self.buffers = {}
        self.lock = threading.Lock()

    def line(self, value):
        if not value.strip():
            return
        if self.target is not None:
            if value.startswith('@panel '):
                self.target.sample('test.telemetry', value[7:], interval=1.0)
            else:
                self.target.event('test.console', value, level=self.level)
        self.events.put(('logged_line', value))

    def write(self, value):
        if value:
            with self.lock:
                thread = threading.get_ident()
                buffer = self.buffers.get(thread, '')+value
                while '\n' in buffer:
                    line, buffer = buffer.split('\n', 1)
                    self.line(line.rstrip('\r'))
                self.buffers[thread] = buffer
        return len(value)

    def flush(self):
        with self.lock:
            buffer = self.buffers.pop(threading.get_ident(), '')
            if buffer:
                self.line(buffer)

    def finish(self):
        with self.lock:
            for buffer in self.buffers.values():
                if buffer:
                    self.line(buffer)
            self.buffers.clear()

    def isatty(self):
        return False


class FactoryWindow:
    def __init__(self, root, *, config_path=None, storage_root=None, preview_only=False, diagnostics=None):
        self.root = root
        self.config_path = Path(config_path).resolve() if config_path else Path(storage_root or state_root())/'station.json'
        self.storage_root = storage_root
        self.preview_only = preview_only
        self.help_view = None
        self.production_network = None
        self.network_monitor = None
        self.network_snapshot = None
        self.bootstrap_thread = None
        self.driver_manager = None
        self.driver_request = None
        self.driver_pending = self.driver_installing = False
        self.driver_preferred = None
        self.driver_snapshot = None
        self.status_messages = {}
        self.config_existed = False
        self.events = queue.Queue()
        self.shutdown = threading.Event()
        self.lock = threading.Lock()
        self.busy = False
        self.closing = False
        self.updating = False
        self.update_thread = self.update_window = None
        self.install_on_close = False
        self.configuring = False
        self.config_revision = 0
        self.dependencies_ready = False
        self.dependency_failures = None
        self.resume_requested = False
        self.demo_present = True
        self.terminal_prompt = None
        self.next_motor = False
        self.stopping = False
        self.last_probe = ''
        self.latest_result = None
        self.worker = None
        self.delivery = None
        self.retiring_deliveries = []
        self.delivery_revision = 0
        self.printer_service = None
        self.retiring_printer_services = []
        self.printer_service_revision = 0
        self.printer_check_thread = None
        self.export_thread = None
        self.last_delivery_message = None
        self.started_sessions = 0
        self.latch = PresenceLatch()
        try:
            self.config_existed = self.config_path.exists()
            self.config = load_config(self.config_path)
            load_error = ''
            load_exception = None
        except Exception as exc:
            self.config = StationConfig(automatic=False)
            load_error = '配置读取失败，自动流程已暂停：' + str(exc)
            load_exception = exc
        # Simulation is reserved for the guarded release self-check. A legacy
        # saved preview flag must never turn the production entry into a demo.
        self.config = replace(self.config, simulation=bool(preview_only))
        settings_path = self.config_path
        self.config = replace(self.config,credentials_file=str(settings_path))
        self.credential_store = CredentialStore(settings_path)
        credential_exception = None
        try:
            self.saved_credentials = self.credential_store.load()
            self.credential_error = ''
        except CredentialStoreError as exc:
            self.saved_credentials = dict.fromkeys(SECRET_FIELDS,'')
            self.credential_error = str(exc)
            credential_exception = exc
        self.diagnostics = diagnostics or DiagnosticLogs(storage_root or state_root(), simulation=self.config.simulation)
        self.diagnostics.failure = lambda message:self.events.put(('log_failure',message))
        if self.diagnostics.last_error:
            self.diagnostics.failure(self.diagnostics.last_error)
        self.diagnostics.register_secret(os.environ.get(self.config.api_key_env, ''))
        for value in self.saved_credentials.values():
            self.diagnostics.register_secret(value)
        self.diagnostics.station.event('configuration.loaded', config=self.config, load_error=load_error,
                                       error=load_exception,level='ERROR' if load_exception else 'INFO')
        if credential_exception:
            self.diagnostics.station.event('configuration.credentials.load_failed',level='ERROR',
                error=credential_exception,path=str(settings_path))
        self.config_error = load_error
        self.auto = tk.BooleanVar(value=self.config.automatic)
        self.page = 'production'
        self.start_requested = False
        self.ready_identity = self.requested_identity = None
        self.ready_to_start = False
        self.scan_in_progress = False
        self.pending_page = None
        self.settings_save_pending = False
        self.production_pause = threading.Event()
        self.handoff_error = ''
        self.mode_generation = 0
        self.health_states = {}
        self.device_health = DeviceHealth()
        self.device_display = {}
        self.poll_due = self.ui_interval_started = time.monotonic()
        self.ui_timing = dict(ticks=0, max_lag_ms=0, max_work_ms=0, max_queue=0, stalls=0)
        self.last_health = 0.0
        self.adapter_monitor = None
        self.adapter_generation = 0
        self.adapter_handshake = AdapterHandshake()
        self.adapter_devices = None
        self.adapter_error = None
        from .operator_view import build_view
        build_view(self)
        self.log_startup()
        if self.credential_error:
            self.write_log('[凭据] '+self.credential_error,level='ERROR')
        root.protocol('WM_DELETE_WINDOW', self.close)
        root.report_callback_exception = self.callback_exception
        root.after(100, self.poll)
        self.bootstrap_dependencies()

    def drivers_blocking(self):
        return bool(getattr(self, 'driver_pending', False) or getattr(self, 'driver_installing', False))

    def configure_driver_manager(self):
        if self.config.simulation or os.name != 'nt' or self.driver_manager is not None:
            return
        from .driver_setup import DriverManager
        def snapshot():
            with self.lock:
                return replace(self.config), self.config_revision
        self.write_log('[驱动] 开始核对已连接设备的驱动、USB 打印端口和打印队列。')
        self.driver_manager = DriverManager(self.storage_root or state_root(), snapshot,
            lambda value: self.events.put(('driver_setup', value)), diagnostics=self.diagnostics)
        self.driver_manager.start()

    def driver_event(self, value):
        state = value['state']
        if state == 'INVENTORY':
            self.driver_snapshot = value['inventory']
            self.write_log('[驱动] '+value['message'], persist=False)
            for issue in value['inventory'].get('issues', []):
                self.write_log('[驱动] '+issue, level='WARNING', persist=False)
            preferred = value['inventory'].get('preferred_printer')
            if preferred and value['revision'] == self.config_revision:
                self.driver_preferred = (preferred, value['revision'])
        elif state == 'NEEDED':
            if value['revision'] != self.config_revision:
                return
            with self.lock:
                self.driver_request = value
                self.driver_pending = True
                self.start_requested = self.ready_to_start = False
            if not self.busy:
                self.stop.config(state='disabled')
            self.write_log('[驱动] '+value['message'], persist=False)
            if not self.busy and self.page == 'production':
                self.show_idle_prompt()
        elif state == 'STAGE':
            event = value['event']
            self.write_log('[驱动] '+event['message'], persist=False,
                level='ERROR' if event['stage']=='failed' else 'INFO')
        elif state in ('DONE', 'FAILED', 'CANCELLED'):
            request = getattr(self, 'driver_request', None)
            if request and value.get('request_id') == request['request_id']:
                with self.lock:
                    self.driver_pending = self.driver_installing = False
                    self.driver_request = None
                self.invalidate_readiness()
            if value.get('message'):
                message = value['message']
                if state == 'FAILED':
                    message += '；请联系工程人员查看日志或运行根目录 install_drivers.cmd。'
                if value.get('reboot_required'):
                    message += '；Windows 要求重启，请由现场负责人安排。'
                self.write_log('[驱动] '+message, persist=False, level='ERROR' if state=='FAILED' else 'INFO')
            self.last_health = 0.0

    def advance_driver_install(self):
        manager = getattr(self, 'driver_manager', None)
        if manager is None:
            return
        with self.lock:
            idle = not (self.closing or getattr(self,'updating',False) or self.busy or self.scan_in_progress or self.control_page.active
                        or self.configuring or self.pending_page is not None or self.settings_save_pending)
            request = getattr(self, 'driver_request', None)
            if not idle or getattr(self, 'driver_installing', False):
                return
            if request:
                if request['revision'] != self.config_revision or manager.request != request['request_id']:
                    return
                self.driver_installing = True
                self.driver_pending = False
                self.start_requested = self.ready_to_start = False
                manager.permission.set()
                self.stop.config(state='disabled')
                if self.page == 'production':
                    self.show_idle_prompt()
                return
            preferred = getattr(self, 'driver_preferred', None)
            self.driver_preferred = None
            if not preferred or preferred[1] != self.config_revision:
                return
            from .station_config import DEFAULT_PRINTER_NAME
            if self.config.printer_name not in ('', DEFAULT_PRINTER_NAME):
                return
            config = replace(self.config, printer_name=preferred[0])
            self.configuring = True
        try:
            save_config(config, self.config_path)
            with self.lock:
                self.config = config
                self.config_revision += 1
            self.vars['printer_name'].set(config.printer_name)
            self.configure_printer_service()
            self.write_log('[驱动] 已采用与标签打印机型号和 USB 端口匹配的现有队列：'+config.printer_name)
            self.invalidate_readiness()
        except Exception as exc:
            self.diagnostics.station.event('driver.queue_selection.failed', level='ERROR', error=exc)
            self.write_log('[驱动] 保存打印队列选择失败：'+str(exc), level='ERROR')
        finally:
            with self.lock:
                self.configuring = False

    def configure_printer_service(self):
        if self.closing: return
        from .printer_service import LocalPrinterService
        self.printer_service_revision += 1
        revision = self.printer_service_revision
        previous = self.printer_service
        if previous is not None:
            previous.stop()
            self.retiring_printer_services.append(previous)
        self.printer_service = None
        if self.config.simulation:
            self.printer_service_state.set('离线自检，不启动打印服务')
            return
        self.write_log('[打印服务] 检查配置地址并准备本机标签打印服务。')
        self.printer_service = LocalPrinterService(replace(self.config),self.storage_root or state_root(),
            diagnostics=self.diagnostics,previous=previous,
            notify=lambda value:self.events.put(('printer_service',dict(value,service_revision=revision))))
        self.printer_service.start()

    def configure_delivery(self):
        if self.closing:
            return
        self.delivery_details = ''
        self.delivery_revision += 1
        revision = self.delivery_revision
        if self.delivery is not None:
            self.delivery.stop()
            self.retiring_deliveries.append(self.delivery)
            self.delivery = None
        if self.config.simulation:
            self.upload_status.set('报告上传：离线预览')
            return
        from .delivery import ReportDelivery
        self.write_log('[报告队列] 正在恢复本机待传记录，检查报告服务与 OSS 配置。')
        self.delivery = ReportDelivery(self.storage_root or state_root(), replace(self.config),
            notify=lambda value:self.events.put(('report_delivery',dict(value,delivery_revision=revision))), diagnostics=self.diagnostics)
        self.delivery.start()

    def show_help(self, event=None):
        if self.closing:
            return 'break'
        try:
            if self.help_view is None:
                from .help_view import HelpWindow
                self.help_view = HelpWindow(self.root)
            self.help_view.show()
            self.diagnostics.current.event('ui.help.opened', page=self.page, busy=self.busy)
        except Exception as exc:
            self.diagnostics.current.event('ui.help.failed', level='ERROR', error=exc)
            self.write_log('使用手册无法打开：'+str(exc))
            messagebox.showerror('使用手册无法打开','请核对软件包是否完整；详细错误已保存在日志目录。',parent=self.root)
        return 'break'

    def show_settings(self):
        if self.closing or getattr(self,'updating',False):
            return
        self.settings_window.transient(self.root)
        self.settings_window.deiconify()
        self.settings_window.lift()
        self.settings_window.focus_set()
        if self.busy or getattr(self, 'driver_installing', False):
            self.settings_error.set('可查看工位配置。当前任务结束后可保存修改。')
        elif self.control_page.active and not self.settings_save_pending:
            self.settings_error.set('调试连接中；修改 CANable 或硬件版本后保存会先停机重连，云端配置不打断调试。')
        self.show_service_keys.set(False)
        for widget in self.secret_widgets.values():
            widget.configure(show='*')
        try:
            self.refresh_environment()
        except Exception as exc:
            self.diagnostics.current.event('ui.settings.environment_failed', level='ERROR', error=exc)
            self.settings_error.set('环境诊断信息未能刷新，详情已写入本次日志。')
        self.firmware_panel.refresh()

    def refresh_serial_field(self, name):
        from .operator_view import serial_choices
        matches, active = self.serial_results.get(name, ((), None))
        shown, choices = serial_choices(self.vars[name].get(), matches, active)
        widget = self.field_widgets[name]
        widget.configure(values=choices)
        self.serial_display[name].set(shown)

    def choose_serial_port(self, name):
        choice = self.serial_display[name].get()
        if choice == '自动探测':
            self.vars[name].set('auto')
        elif choice in self.serial_results.get(name, ((), None))[0]:
            self.vars[name].set(choice)
        self.refresh_serial_field(name)
        self.selection_changed(name)

    def show_adapter_status(self):
        info = inventory_status(getattr(self,'adapter_inventory',None), self.config.adapter_sn)
        if info:
            if info['state']=='CONNECTING':
                if self.busy:
                    return
                with self.lock:
                    info = self.adapter_handshake.info(self.config.adapter_sn)
                if self.page=='production' and not self.config.automatic:
                    info = dict(state='WAITING',detail='已发现 CANable，设备监视已暂停 · '+self.config.adapter_sn)
            self.device_state('can', info['state'], info['detail'])
            if self.terminal_prompt and self.latch.wait_removal and not self.busy and self.page=='production':
                self.show_idle_prompt(dict(waiting_removal=True, device_states={'can':info['state']}))

    def update_adapters(self, value):
        self.restart_idle_probes(inventory=value)
        if value.get('checking'):
            self.show_adapter_status()
            return
        self.adapter_devices = value['devices']
        self.adapter_error = value.get('error')
        serials = sorted({item['serial_number'] for item in self.adapter_devices})
        self.devices.configure(values=serials)
        enumeration_error=str(value['error']) if value.get('error') else ''
        self.status_log('adapter.inventory',(tuple(serials),enumeration_error),
            '[CANable 枚举] '+('失败：'+enumeration_error if enumeration_error else
                f'发现 {len(serials)} 只：'+('、'.join(serials) or '未检测到适配器')),
            level='WARNING' if enumeration_error else 'INFO')
        error = value.get('error')
        if error is None:
            self.control_page.observe_adapters(serials)
            self.select_single_adapter()
            if self.vars['adapter_sn'].get() not in serials:
                self.vars['adapter_sn'].set(self.config.adapter_sn if self.config.adapter_sn in serials else '')
        else:
            self.vars['adapter_sn'].set('')
        self.show_adapter_status()
        try:
            # ttk copies -values into its popup listbox only when posting.
            # Keep that list current even if the dropdown is already open.
            popup = self.devices.tk.call('ttk::combobox::PopdownWindow', str(self.devices))
            self.devices.tk.call('ttk::combobox::ConfigureListbox', str(self.devices))
            if self.devices.tk.getboolean(self.devices.tk.call('winfo', 'ismapped', popup)):
                if serials:
                    self.devices.tk.call('ttk::combobox::PlacePopdown', str(self.devices), popup)
                else:
                    self.devices.tk.call('ttk::combobox::Unpost', str(self.devices))
        except tk.TclError as exc:
            self.diagnostics.current.event('ui.adapter_popup.refresh_failed',level='WARNING',error=exc)
        self.diagnostics.current.event('devices.can.watch.changed', devices=self.adapter_devices,
                                      selected_serial=self.config.adapter_sn, error=error,
                                      level='WARNING' if error else 'INFO')

    def select_single_adapter(self):
        if (self.adapter_error is not None or (getattr(self,'adapter_inventory',None) or {}).get('checking')
                or self.adapter_devices is None or self.busy or self.closing
                or self.control_page.active or self.pending_page is not None):
            return
        if len(self.adapter_devices)>1 and self.config.adapter_auto_selected:
            self.save_adapter_selection('', reason='multiple_adapters')
        elif len(self.adapter_devices)==1:
            serial = self.adapter_devices[0]['serial_number']
            if self.config.adapter_sn != serial:
                self.save_adapter_selection(serial, reason='only_adapter')

    def save_adapter_selection(self, serial, *, reason):
        with self.lock:
            if self.closing or self.configuring:
                return
            self.configuring = True
            previous = self.config.adapter_sn
            config = replace(self.config, adapter_sn=serial, adapter_auto_selected=(reason=='only_adapter'))
        try:
            # Commit only the current config, never other half-edited UI fields.
            save_config(config, self.config_path)
            with self.lock:
                self.config = config
                self.config_revision += 1
                self.invalidate_readiness({'can','motor'})
            self.vars['adapter_sn'].set(serial)
            self.diagnostics.current.event('configuration.adapter_selected' if serial else 'configuration.adapter_removed',
                                           previous_serial=previous, selected_serial=serial, reason=reason, busy=self.busy)
        except Exception as exc:
            self.config_error = '保存 CANable 选择失败：'+str(exc)
            self.settings_error.set(self.config_error)
            self.diagnostics.current.event('configuration.adapter_clear.failed', level='ERROR', error=exc)
            self.write_log(self.config_error)
            self.ready_to_start = self.start_requested = False
            self.stop.config(state='disabled')
        finally:
            with self.lock:
                self.configuring = False

    def restart_idle_probes(self, *, inventory=None):
        with self.lock:
            if inventory is not None:
                self.adapter_inventory = inventory
            self.adapter_generation += 1
            self.adapter_handshake = AdapterHandshake()
            self.latch.reset_observations()
            self.last_health = 0
            if self.busy:
                return
            self.start_requested = self.ready_to_start = False
            self.ready_identity = None
        self.stop.config(state='disabled')

    def debug_settings_require_restart(self):
        try:
            hardware = ''.join(hardware_input_value(part,self.hardware_vars[part].get()) for part in 'ABCD')
            return ((self.vars['adapter_sn'].get().strip() or self.config.adapter_sn) != self.config.adapter_sn or
                    hardware != self.config.hardware_version)
        except (AttributeError,KeyError,ValueError):
            return True

    def finish_settings(self):
        if self.busy or getattr(self, 'driver_installing', False):
            self.settings_error.set('当前任务仍在运行，请在结束后保存修改。')
            return
        if self.settings_save_pending:
            return
        if (self.page == 'control' or self.control_page.active) and self.debug_settings_require_restart():
            self.settings_save_pending=True
            self.control_page.leave()
            self.settings_error.set('正在停止调试并释放连接，完成后保存配置并自动连接…')
            self.diagnostics.current.event('configuration.debug_release.requested')
            self.advance_settings_save()
            return
        if self.apply_config(commit_services=True):
            self.settings_window.withdraw()

    def advance_settings_save(self):
        if self.closing or not self.settings_save_pending or self.control_page.active:
            return
        self.settings_save_pending=False
        session=self.control_page.session
        if session is not None and not session.cleanup_confirmed:
            self.handoff_error=session.failure or '调试连接释放未确认'
            self.settings_error.set('保存暂停：'+self.handoff_error)
            self.diagnostics.current.event('configuration.debug_release.failed',level='ERROR',reason=self.handoff_error)
            return
        if self.apply_config(commit_services=True):
            self.control_page.finish_storage()
            self.settings_window.withdraw()
            self.diagnostics.current.event('configuration.debug_release.complete')
            if self.page == 'control' and self.pending_page is None and not self.handoff_error:
                self.control_page.enter()

    def discard_settings_edits(self):
        for name, variable in self.vars.items():
            value = getattr(self.config,name)
            if name == 'adapter_sn' and not any(item.get('serial_number') == value for item in (self.adapter_devices or [])):
                value = ''
            variable.set('自动当天' if name == 'production_date' and not value else str(value))
        for part, variable in self.hardware_vars.items():
            variable.set(self.config.hardware_version['ABCD'.index(part)])
        for name, variable in self.secret_vars.items():
            variable.set(self.saved_credentials.get(name,''))
        for name in self.serial_display:
            self.refresh_serial_field(name)
        self.category.configure(values=material_options(self.config.project))
        self.subcategory.configure(values=material_options(self.config.project,self.config.category))
        self.settings_error.set('')

    def close_settings(self):
        if not self.settings_save_pending:
            self.discard_settings_edits()
            self.settings_window.withdraw()

    def show_logs(self):
        self.log.see('end')
        self.log.focus_set()

    def switch_page(self, name):
        if self.closing or getattr(self,'updating',False):
            return
        if name not in ('production','control','labels'):
            raise ValueError('未知页面')
        if name == self.page and self.pending_page is None:
            return
        with self.lock:
            previous = self.page
            self.production_pause.set()
            self.pending_page = name
            self.page = name
            self.start_requested = self.resume_requested = self.ready_to_start = False
            self.mode_generation += 1
            self.adapter_handshake = AdapterHandshake()
        WindowConsole.cancelled.set()
        self.control_page.leave()
        self.production_page.pack_forget()
        self.control_page.frame.pack_forget()
        if previous == 'labels':
            self.label_page.pack_forget()
        (self.label_page if name == 'labels' else self.production_page if name == 'production' else self.control_page.frame).pack(fill='both',expand=True)
        for key,button in self.nav_buttons.items():
            button.config(state='disabled' if key == name else 'normal')
        message = '正在结束产测并等待连接释放…' if name=='control' else '正在失能并退出调试，随后恢复产测设备检查…'
        self.control_page.message.set(message)
        self.banner.set(message)
        self.stop.config(state='disabled')
        self.diagnostics.current.event('mode.handoff.requested', previous_page=previous, target_page=name,
            generation=self.mode_generation, production_busy=self.busy, scanning=self.scan_in_progress)
        self.advance_page_transition()

    def station_cancelled(self):
        return self.shutdown.is_set() or self.production_pause.is_set() or WindowConsole.cancelled.is_set()

    def sn_configuration_ready(self,config):
        return bool(config.simulation or not self.credential_error and (
            self.saved_credentials.get('sn_api_key') or os.environ.get(config.api_key_env,'')))

    def advance_page_transition(self):
        if self.closing or self.pending_page is None or self.busy or self.scan_in_progress or self.control_page.active:
            return
        if self.device_health.owns_serial:
            self.banner.set('正在释放产测设备连接' if not self.device_health.release_error else '设备连接释放未确认')
            self.hint.set(self.device_health.release_error or '请稍候，完成后自动切换页面。')
            return
        target, self.pending_page = self.pending_page, None
        session = self.control_page.session
        if session is not None and not session.cleanup_confirmed:
            self.handoff_error = session.failure or '调试连接的失能或资源释放未确认'
        if self.handoff_error:
            self.control_page.want_connection=False
            text='模式切换暂停：'+self.handoff_error
            self.control_page.message.set(text)
            self.banner.set(text)
            self.diagnostics.current.event('mode.handoff.failed', level='ERROR', target_page=target, reason=self.handoff_error)
            return
        self.control_page.finish_storage()
        self.diagnostics.current.event('mode.handoff.complete', target_page=target, generation=self.mode_generation)
        if target == 'labels':
            return
        if target == 'control':
            self.control_page.enter()
        else:
            self.last_health=0.0
            self.latch.reset_observations()
            WindowConsole.cancelled.clear()
            self.production_pause.clear()
            self.show_adapter_status()
            if getattr(self,'terminal_prompt',None):
                self.set_prompt(*self.terminal_prompt)
            else:
                self.banner.set('正在恢复产测设备检查')
                self.hint.set('请稍候，工位正在重新识别设备。')

    def start_or_stop(self):
        if self.closing or getattr(self,'updating',False):
            return
        if self.busy:
            self.request_stop()
            return
        if self.drivers_blocking() or self.page != 'production' or self.control_page.active or not self.ready_to_start:
            return
        if not self.config.simulation and not self.production_network.ready():
            self.stop.config(state='disabled')
            if self.production_network.state() == 'OFFLINE':
                self.set_prompt('请连接网络并确认 MES 可达','恢复网络后可开始正式产测。')
            else:
                self.set_prompt('正在确认 MES 网络，请稍候','确认连通后可开始正式产测。')
            return
        WindowConsole.cancelled.clear()
        with self.lock:
            self.requested_identity = self.ready_identity
            self.start_requested = True
        self.diagnostics.current.event('operator.start_requested', '工人点击开始',config=self.config,
                                       device_health=self.health_states,identity=self.requested_identity)
        self.stop.config(state='disabled')
        self.banner.set('请保持连接，正在核对本件电机')
        self.hint.set('正在复核电机身份和 MES 网络，确认后自动开始。')

    def device_state(self, name, state, detail):
        if self.device_display.get(name)==(state,detail):
            return
        self.device_display[name]=(state,detail)
        titles={'READY':'已连接','CONNECTING':'连接中','OFFLINE':'未连接','ERROR':'连接异常','SIMULATED':'模拟就绪',
                'CHECKING':'检测中','IN_USE':'测试使用中','UNKNOWN':'待确认','WAITING':'等待检测','STANDBY':'工序待用'}
        colors={'READY':'#138365','CONNECTING':'#B27813','SIMULATED':'#138365','ERROR':'#C13F50','OFFLINE':'#8491A4',
                'CHECKING':'#2563EB','IN_USE':'#2563EB','UNKNOWN':'#B27813','STANDBY':'#8491A4'}
        route=str(detail)
        if name in ('dyno','power') and state in ('READY','IN_USE'):
            route=route.split(' · ',1)[0]
            if name=='power':
                route+=' · '+('输出开启' if any(item in str(detail) for item in ('输出开启','输出已开启')) else
                              '输出关闭' if any(item in str(detail) for item in ('输出关闭','输出已关闭')) else '输出待回读')
        title=READINESS_LABELS.get(name,name)
        self.status_log('device.'+name,(state,route),f'[{title}] '+titles.get(state,state)+'；'+str(detail),
            level='ERROR' if state=='ERROR' else 'WARNING' if state in ('OFFLINE','UNKNOWN') else 'INFO')
        value,label,hint=self.device_widgets[name]
        value.set('● '+titles.get(state,state))
        label.config(foreground=colors.get(state,'#8491A4'))
        detail=' '.join(self.diagnostics.redact(str(detail)).split())
        hint.set(detail if len(detail)<=65 else detail[:64]+'…')

    def selection_changed(self, name):
        if name in ('project','category','subcategory','factory'):
            self.vars[name].set(self.vars[name].get().strip().upper())
        if name in ('project', 'category'):
            self.category['values'] = material_options(self.vars['project'].get())
            self.subcategory['values'] = material_options(self.vars['project'].get(),self.vars['category'].get())
        self.settings_error.set('修改尚未生效；点击“保存并关闭”后统一应用。')

    def hardware_changed(self, part):
        self.settings_error.set('修改尚未生效；点击“保存并关闭”后统一应用。')

    def invalidate_readiness(self, devices=None):
        devices = {'can','motor','dyno','power','printer'} if devices is None else set(devices)
        if 'can' in devices:
            self.adapter_handshake = AdapterHandshake()
        if devices:
            self.last_health = 0.0
            self.health_states = {k:v for k,v in self.health_states.items() if k not in devices}
        if 'motor' in devices:
            self.latch.reset_observations()
        self.ready_to_start = self.start_requested = self.resume_requested = False
        self.ready_identity = self.requested_identity = None
        if not self.busy:
            self.stop.config(state='disabled')
            if self.page == 'production':
                self.show_idle_prompt()
                for name in ('can','motor','dyno','power','printer'):
                    if name in devices:
                        self.device_state(name,'CHECKING' if self.config.automatic else 'WAITING',
                                          '配置已更新，正在重新检查' if self.config.automatic else '设备监视已暂停')

    def production_event_current(self, value):
        return (not self.closing and not getattr(self,'updating',False) and not self.configuring and self.page == 'production'
            and self.pending_page is None and (self.busy or not self.drivers_blocking())
            and ('adapter_generation' not in value or value['adapter_generation']==getattr(self,'adapter_generation',0))
            and value.get('config_revision',self.config_revision) == self.config_revision
            and value.get('mode_generation',self.mode_generation) == self.mode_generation)

    def apply_config(self, *, commit_services=False):
        persisted = False
        with self.lock:
            blocked_debug = self.control_page.active and (not commit_services or self.debug_settings_require_restart())
            if self.closing or self.configuring or self.busy or blocked_debug or getattr(self, 'driver_installing', False):
                if self.control_page.active:
                    self.settings_error.set('调试连接中；修改将在“保存并关闭”后生效。')
                return False
            self.configuring = True
        try:
            values = {k: v.get().strip() for k, v in self.vars.items()}
            if not commit_services:
                values = {key:str(getattr(self.config,key)) for key in values if key not in self.service_fields}
            hardware = {part:(hardware_input_value(part,self.hardware_vars[part].get()) if commit_services else
                              self.config.hardware_version[index]) for index,part in enumerate('ABCD')}
            values['hardware_version'] = ''.join(hardware.values())
            for name in ('project','category','subcategory','factory'):
                values[name] = values[name].upper()
            if values['production_date'].lower() in ('auto','自动当天'):
                values['production_date'] = ''
            values['model'] = values['hardware_version'][1:]
            if 'max_test_torque_nm' in values:
                try:
                    values['max_test_torque_nm'] = float(values['max_test_torque_nm'])
                except ValueError:
                    raise ValueError('请填写 KT / T-N 最大扭矩，单位 Nm') from None
            if 'kt_error_limit_pct' in values:
                values['kt_error_limit_pct'] = float(values['kt_error_limit_pct'])
            if 'printer_copies' in values:
                values['printer_copies'] = int(values['printer_copies'])
            if commit_services and not values['adapter_sn']:
                # The offline selector is blank while its saved USB binding is still valid.
                values['adapter_sn'] = self.config.adapter_sn
            if commit_services and values['adapter_sn'] != self.config.adapter_sn:
                values['adapter_auto_selected'] = False
            config = replace(self.config, **values, automatic=self.auto.get(),
                             simulation=bool(self.preview_only))
            desired = {key:variable.get().strip() for key,variable in self.secret_vars.items()} if commit_services else self.saved_credentials
            for value in desired.values():
                self.diagnostics.register_secret(value)
            credentials_changed = commit_services and (desired!=self.saved_credentials or bool(self.credential_error and any(desired.values())))
            if config != self.config or credentials_changed or commit_services or not self.config_path.exists():
                save_config(config, self.config_path,credentials=desired if credentials_changed else None)
            persisted = True
            with self.lock:
                previous_config = self.config
                changed_mode = config.simulation != self.config.simulation
                reenabled = config.automatic and not self.config.automatic
                delivery_fields = ('report_upload_url','report_api_key_header','upload_config','oss_endpoint','oss_bucket','oss_region','oss_prefix')
                changed_delivery = changed_mode or credentials_changed or any(
                    getattr(config,key)!=getattr(self.config,key) for key in delivery_fields)
                changed_printer = changed_mode or any(getattr(config,key)!=getattr(self.config,key) for key in (
                    'printer_url','printer_name','printer_status_path','printer_print_path'))
                self.config = config
                if config != previous_config or credentials_changed:
                    self.config_revision += 1
                    affected = set()
                    if changed_mode or reenabled:
                        affected.update(('can','motor','dyno','power','printer'))
                    elif config.automatic != previous_config.automatic:
                        affected.update(('motor','dyno','power','printer'))
                    if config.adapter_sn != previous_config.adapter_sn:
                        affected.update(('can','motor'))
                    if config.dyno_port != previous_config.dyno_port:
                        affected.update(('dyno','power'))
                    if config.power_port != previous_config.power_port:
                        affected.add('power')
                    if changed_printer:
                        affected.add('printer')
                    self.invalidate_readiness(affected)
            if credentials_changed:
                changed = [key for key in SECRET_FIELDS if desired[key]!=self.saved_credentials[key]]
                self.saved_credentials = dict(desired)
                self.credential_error = ''
                self.diagnostics.current.event('configuration.credentials.changed',fields=changed,
                                               configured_fields=[key for key,value in desired.items() if value])
            previous_values = asdict(previous_config)
            changes = {key:dict(before=previous_values[key],after=value)
                       for key,value in asdict(config).items() if previous_values[key] != value}
            self.diagnostics.register_secret(os.environ.get(config.api_key_env, ''))
            if changes:
                self.diagnostics.current.event('configuration.changed', changes=changes)
            if commit_services:
                self.write_log('[配置] 工位设置已保存。')
                self.log_configuration()
            had_error = bool(self.config_error)
            self.config_error = ''
            self.settings_error.set('')
            if commit_services:
                for name in ('project','category','subcategory','factory','hardware_version'):
                    self.vars[name].set(values[name])
                self.category.configure(values=material_options(config.project))
                self.subcategory.configure(values=material_options(config.project,config.category))
                self.vars['production_date'].set(values['production_date'] or '自动当天')
            if config.adapter_sn != previous_config.adapter_sn:
                self.last_health = 0.0
                self.show_adapter_status()
            if commit_services:
                self.show_service_keys.set(False)
                for widget in self.secret_widgets.values():
                    widget.configure(show='*')
            if commit_services:
                for part,code in hardware.items():
                    self.hardware_vars[part].set(code)
            if had_error:
                self.show_idle_prompt()
            if reenabled:
                WindowConsole.cancelled.clear()
            if changed_mode:
                self.diagnostics.finish_connection('mode_changed')
                self.diagnostics.simulation = config.simulation
                self.latch = PresenceLatch()
                self.latest_result = None
                self.current_sn.set('—')
                self.sn_phase.set('SN · 等待识别')
                self.last_health = 0.0
            if self.dependencies_ready and changed_delivery:
                self.configure_delivery()
            if self.dependencies_ready and changed_printer:
                self.configure_printer_service()
            if config.hardware_version[1] != previous_config.hardware_version[1]:
                self.firmware_panel.refresh()
            self.refresh_environment()
            return True
        except Exception as exc:
            message = ('配置已保存，但应用时出现异常：' if persisted else '配置未保存：') + str(exc)
            if message != self.config_error:
                self.diagnostics.current.event('configuration.apply_failed' if persisted else 'configuration.rejected',
                                               message,level='ERROR',error=exc,persisted=persisted)
                self.write_log(message)
            self.config_error = message
            self.settings_error.set(message)
            self.ready_to_start = False
            self.start_requested = False
            self.stop.config(state='disabled')
            self.show_idle_prompt()
            return False
        finally:
            with self.lock:
                self.configuring = False

    def status_log(self, key, signature, message, *, level='INFO', persist=True):
        if self.status_messages.get(key)==signature:
            return
        self.status_messages[key]=signature
        self.write_log(message,level=level,persist=persist)

    def log_startup(self):
        from .version import VERSION_LABEL
        self.write_log(f'[启动] 上位机 {VERSION_LABEL} · {platform.system()} {platform.release()} · '+
            ('独立 EXE' if getattr(sys,'frozen',False) else 'Python 源码')+f' · 进程 {os.getpid()}')
        if getattr(self,'config_error',''):
            self.write_log('[配置] 载入失败，已使用默认参数并暂停设备监视；原文件：'+str(self.config_path)+
                '；'+self.config_error,level='ERROR')
        else:
            self.write_log('[配置] '+('已读取工位配置：' if self.config_existed else '首次启动，使用默认工位配置：')+str(self.config_path))
        self.write_log('[存储] 工位数据目录：'+str(self.storage_root or state_root()))
        self.write_log('[日志] 当前启动记录：'+str(self.diagnostics.station.path)+'；日志保留 30 天。')
        self.log_configuration()
        self.write_log('[探测] '+('设备监视已启用，等待环境就绪后探测硬件。' if self.config.automatic else
            '设备监视已暂停，可在工位配置 → 维护与诊断中启用。'))
        if self.config.automatic and not self.config.simulation:
            self.write_log('[探测顺序] 枚举 CANable → 监听测功机 → 查询磁粉加载电源 → 核对电机 ID / SN。打印队列并行查询。')
        if self.config.simulation:
            self.write_log('[离线自检] 硬件与网络使用隔离模拟，不访问现场设备。')

    def log_configuration(self):
        from .environment import credential_status, CREDENTIAL_LABELS
        from .firmware import firmware_root
        config=self.config
        target = config.target_id if config.target_id is not None else '未定义'
        self.write_log(f'[工位] 产品目标 ID {target}；产品 {config.project} / {config.category} / '+
            f'{config.subcategory}；工厂 {config.factory}；硬件 ABCD {config.hardware_version}')
        self.write_log(f'[串口] 测功机 {config.dyno_port}（扭矩方向：{config.dyno_torque_direction}）；电源 {config.power_port}')
        self.write_log('[SN] 临时 SN '+config.base_sn+'；正式 SN 由 MES 分配。')
        self.write_log('[固件] APP 文件夹：'+str(firmware_root(config))+'；APP 文件校验在后台进行。')
        self.write_log('[取号配置] '+config.mes_url.rstrip('/')+config.mes_sn_path)
        self.write_log('[打印配置] '+config.printer_url.rstrip('/')+config.printer_status_path+
            '；队列 '+(config.printer_name or '服务默认队列')+f'；每台 {config.printer_copies} 份')
        self.write_log('[报告配置] '+(config.report_upload_url or '使用旧版配置中的报告地址'))
        self.write_log('[OSS 配置] '+config.oss_endpoint+' / '+config.oss_bucket+' / '+config.oss_region+
            '；对象前缀 '+(config.oss_prefix or '桶根目录'))
        states=credential_status(config,self.saved_credentials,credential_error=self.credential_error)
        self.write_log('[凭据] '+'；'.join(CREDENTIAL_LABELS[name]+' '+state for name,state in states.items())+
            '。仅检查配置是否存在，鉴权结果以实际请求为准。')

    def write_log(self, value, *, persist=True, level='INFO'):
        value = self.diagnostics.redact(str(value))
        following = not self.log.winfo_ismapped() or self.log.yview()[1]>=.995
        self.log.config(state='normal')
        stamp=datetime.now(LOCAL_TIME).strftime('%H:%M:%S.%f')[:-3]
        self.log.insert('end', f'[{stamp}] '+value.rstrip()+'\n',level)
        if following: self.log.see('end')
        self.log.config(state='disabled')
        # The UI is bounded; detailed evidence is written independently by the worker.
        lines=int(self.log.index('end-1c').split('.')[0])
        if lines > 2200:
            self.log.config(state='normal')
            self.log.delete('1.0',f'{lines-2000}.0')
            self.log.config(state='disabled')
        if persist:
            self.diagnostics.current.event('ui.message', value.rstrip(),level=level)

    def callback_exception(self, exception_type, exception, tb):
        self.diagnostics.current.event('application.tk_exception', '界面回调异常', level='ERROR',
                                       error=exception.with_traceback(tb))
        self.write_log('界面操作异常，完整堆栈已保存到日志目录。',persist=False)

    def bootstrap_dependencies(self):
        self.write_log('[环境] 开始加载串口、报告渲染和云端客户端组件。')
        if not self.config.simulation:
            from .network_status import NetworkMonitor, ProductionNetwork
            self.write_log('[网络] 正在读取 Wi-Fi / 有线网络、IP、网关和 DNS 配置。')
            self.network_monitor = NetworkMonitor(lambda value:self.events.put(('network_status',value)),
                self.shutdown,self.diagnostics)
            self.production_network = ProductionNetwork(lambda:self.config.mes_url,self.shutdown,
                lambda online:self.events.put(('mes_reachability',online)))
            self.production_network.start()
            self.network_monitor.start()
        def worker():
            missing = []
            for module, package in PYTHON_DEPENDENCIES.items():
                if self.shutdown.is_set(): return
                started = time.perf_counter()
                self.diagnostics.station.event('environment.dependency.checking',module=module,package=package)
                try:
                    importlib.import_module(module)
                except Exception as exc:
                    missing.append(package)
                    self.diagnostics.station.event('environment.dependency.failed', level='ERROR',
                        error=exc, module=module, package=package)
                    self.events.put(('dependency',dict(module=module,package=package,ok=False,error=str(exc))))
                else:
                    self.diagnostics.station.event('environment.dependency.ready', module=module,package=package,
                        elapsed_s=round(time.perf_counter()-started,4))
                    self.events.put(('dependency',dict(module=module,package=package,ok=True)))
            self.events.put(('ready', missing))
            if not self.config.simulation and not self.shutdown.is_set():
                try:
                    from .retention import trim_history
                    trim_history(self.diagnostics, self.shutdown.is_set)
                except Exception as exc:
                    self.diagnostics.station.event('retention.failed','容量检查未完成',level='WARNING',error=exc)
        self.bootstrap_thread = threading.Thread(target=worker,name='dependency-check',daemon=True)
        self.bootstrap_thread.start()

    def refresh_environment(self):
        from .environment import credential_status, environment_summary, CREDENTIAL_LABELS
        states = credential_status(self.config, self.saved_credentials, credential_error=self.credential_error)
        self.diagnostics.snapshot('configuration.credential_sources',
            [dict(field=name,status=state) for name,state in states.items()])
        self.credential_notice.set('；'.join(CREDENTIAL_LABELS[name]+'：'+value for name,value in states.items()) +
            '\n以上为已保存状态，未验证密钥有效性。修改后点击“保存并关闭”，密钥由 Windows 当前用户加密保存。')
        text = environment_summary(self.config, self.saved_credentials, config_path=self.config_path,
            storage_root=self.storage_root or state_root(), dependency_failures=self.dependency_failures,
            credential_error=self.credential_error, failure=getattr(self,'last_failure',None))
        text += '\n\n当前界面状态（最近一次检查）：'
        for name,title in (('can','CAN 适配器'),('motor','待测电机'),('dyno','测功机'),('power','电源'),('printer','标签打印机')):
            state,_,detail = self.device_widgets[name]
            text += '\n'+title+'：'+state.get()+'；'+detail.get()
        text += '\n'+self.upload_status.get()
        text += '\n本机打印服务：'+self.printer_service_state.get()
        if getattr(self,'network_snapshot',None) is not None:
            from .network_status import network_messages
            text += '\n\n本机网络状态（最近一次检查）：\n'+'\n'.join(message for _,message in network_messages(self.network_snapshot))
        if getattr(self,'driver_snapshot',None) is not None:
            text += '\n\n本机驱动检查（最近一次快照）：\n'+json.dumps(self.driver_snapshot,ensure_ascii=False,indent=2)
        text += '\n驱动准备：'+('安装中' if getattr(self,'driver_installing',False) else '等待工位空闲' if getattr(self,'driver_pending',False) else '空闲')
        text += '\n当前日志：'+str(self.diagnostics.current.path)
        if self.config_error or self.handoff_error:
            text += '\n当前异常：'+(self.config_error or self.handoff_error)
        self.environment_text.configure(state='normal')
        self.environment_text.delete('1.0','end')
        self.environment_text.insert('1.0',self.diagnostics.redact(text))
        self.environment_text.configure(state='disabled')

    def copy_environment(self):
        self.refresh_environment()
        self.root.clipboard_clear()
        self.root.clipboard_append(self.environment_text.get('1.0','end-1c'))
        self.settings_notice.set('诊断信息已复制；不包含密钥内容。')

    def export_session_logs(self):
        if self.closing or self.export_thread and self.export_thread.is_alive():
            return
        filename = filedialog.asksaveasfilename(parent=self.settings_window,title='导出本次启动日志',
            initialfile='工位诊断-'+datetime.now().strftime('%Y%m%d-%H%M%S')+'.zip',
            defaultextension='.zip',filetypes=[('ZIP 压缩文件','*.zip')])
        if not filename:
            return
        self.export_button.config(state='disabled')
        self.settings_notice.set('正在导出本次运行日志…')
        def save():
            try:
                self.diagnostics.export_boot(filename)
                self.events.put(('logs_exported',(True,filename)))
            except Exception as exc:
                self.diagnostics.current.event('logs.export_failed',level='ERROR',error=exc)
                self.events.put(('logs_exported',(False,str(exc))))
        self.export_thread=threading.Thread(target=save,name='diagnostic-export',daemon=True)
        self.export_thread.start()
        self.diagnostics.current.event('ui.environment.copied', '已复制本机运行环境与配置摘要', contains_credentials=False)

    def open_printer_config(self):
        from .printer_service import prepare_config,local_endpoint,service_config_path
        if not local_endpoint(self.config) or self.printer_service is not None and self.printer_service.external:
            self.settings_notice.set('当前使用外部打印服务，请在该服务目录中修改标签配置。')
            return
        try:
            path=service_config_path(self.storage_root or state_root())
            if not path.exists(): path=prepare_config(self.config,self.storage_root or state_root())
            import subprocess
            subprocess.Popen([str(Path(os.environ.get('SystemRoot',r'C:\Windows'))/'System32/notepad.exe'),str(path)])
            self.settings_notice.set('标签配置已打开；修改保存后重新启动上位机生效。')
            self.diagnostics.current.event('ui.printer_config.opened',path=str(path))
        except Exception as exc:
            self.settings_error.set('无法打开打印服务配置：'+str(exc))
            self.diagnostics.current.event('ui.printer_config.failed',level='ERROR',error=exc)

    def open_firmware_directory(self):
        from .firmware_library import firmware_root
        directory = firmware_root()
        try:
            directory.mkdir(parents=True, exist_ok=True)
            os.startfile(directory)
        except OSError as exc:
            self.diagnostics.current.event('firmware.directory.failed', level='ERROR', error=exc, directory=str(directory))
            self.settings_error.set('无法打开固件目录：'+str(exc))

    def check_printer_service(self, *, test_print=False):
        if self.busy:
            self.settings_notice.set('产测进行中，结束后可检查或试打标签。')
            return
        if self.closing or self.printer_check_thread is not None and self.printer_check_thread.is_alive(): return
        config,revision=replace(self.config),self.config_revision
        if test_print: config=replace(config,printer_copies=1)
        self.settings_notice.set('正在试打一张 TEST-SN-0001 标签…' if test_print else '正在检查已保存的打印配置…')
        self.printer_check_button.config(state='disabled')
        self.printer_test_button.config(state='disabled')
        def check():
            from .integrations import PrinterClient
            with log_scope(self.diagnostics.current.bind(phase='printer_check')):
                try:
                    reply=PrinterClient(config).ready(fresh=True)
                    item=None
                    if test_print:
                        if self.closing: raise InterruptedError('上位机正在退出，未提交测试标签')
                        item=PrinterClient(config).print_sn('TEST-SN-0001')
                    self.events.put(('printer_check',dict(config_revision=revision,ok=True,response=reply,
                        test_print=test_print,print_result=item)))
                except Exception as exc:
                    context=getattr(exc,'diagnostic_context',{})
                    self.events.put(('printer_check',dict(config_revision=revision,ok=False,message=str(exc),
                        response=context.get('response',{}),diagnostic=self.diagnostics.redact(error_details(exc)))))
        self.printer_check_thread=threading.Thread(target=check,name='printer-service-check',daemon=True)
        self.printer_check_thread.start()

    def controller(self):
        try:
            self.run_controller()
        finally:
            try:
                with log_scope(self.diagnostics.current.bind(phase='hardware_handoff')):
                    self.device_health.release('controller_exit')
            except Exception as exc:
                self.handoff_error = '设备连接释放未确认：'+str(exc)
                self.diagnostics.current.event('hardware.controller.cleanup_failed',level='ERROR',error=exc)

    def run_controller(self):
        """One owner: idle monitoring -> released -> test -> fresh monitoring."""
        last_message = ''
        last_candidate = last_probe_key = last_station_error = None
        completed_identity, completed_here = None, False
        recent_node = None
        next_scan_id = 1
        last_motor_response = None
        previous_route = None
        motor_loss = ConnectionCheck(MOTOR_FEEDBACK_TIMEOUT_S)
        health_deferred_at = None
        firmware_check_at = 0
        firmware_revision = None
        firmware_issue = firmware_file = firmware_sha256 = ''
        while not self.shutdown.wait(.25 if self.latch.wait_removal or next_scan_id != 1 else .6):
            self.diagnostics.cleanup()
            with self.lock:
                config = replace(self.config)
                revision, mode_generation = self.config_revision, self.mode_generation
                adapter_generation = getattr(self, 'adapter_generation', 0)
                inventory = getattr(self, 'adapter_inventory', None)
                handshake_info = self.adapter_handshake.info(config.adapter_sn) if inventory and config.adapter_sn else None
                generation = dict(config_revision=revision, mode_generation=mode_generation, adapter_generation=adapter_generation)
                if self.drivers_blocking():
                    # Re-emit the current operator prompt when driver preparation ends.
                    last_candidate = last_probe_key = None
                paused = (self.closing or self.shutdown.is_set() or self.configuring
                        or not self.dependencies_ready or not config.automatic or self.page != 'production'
                        or self.production_pause.is_set() or self.control_page.active or self.drivers_blocking())
                if not paused:
                    self.scan_in_progress = True
                    start_before_probe = self.start_requested
                    WindowConsole.cancelled.clear()
            if paused:
                motor_loss = ConnectionCheck(MOTOR_FEEDBACK_TIMEOUT_S)
                last_motor_response = None
                if previous_route is not None:
                    with self.lock:
                        self.latch.reset_observations()
                    previous_route = None
                try:
                    if not self.configuring:
                        with log_scope(self.diagnostics.current.bind(phase='hardware_handoff')):
                            self.device_health.release('monitor_paused')
                except Exception:
                    pass  # Ownership is retained and page handoff waits; the release logs its failure.
                continue
            try:
                probe_latch = self.latch
                # Serial checks and file access can be slow. Read motor identity last
                # so readiness and removal use a new sample, with one CAN session per scan.
                now = time.monotonic()
                if not probe_latch.prioritizes_motor:
                    health_deferred_at = None
                elif health_deferred_at is None:
                    health_deferred_at = now
                if now-self.last_health > 2 and (health_deferred_at is None or now-health_deferred_at >= 1.5):
                    health_deferred_at = None
                    with log_scope(self.diagnostics.current.bind(phase='device_health')):
                        health = self.device_health.check(config,
                            emit=lambda name,info:self.events.put(('device_health',dict(name=name,info=info,
                                **generation))),cancelled=self.station_cancelled,
                                generation=(mode_generation,), adapter_inventory=inventory, handshake_info=handshake_info,
                                inventory_emit=lambda info:self.events.put(('serial_inventory',dict(info,**generation))))
                    with self.lock:
                        if (self.configuring or revision != self.config_revision or config != self.config
                                or mode_generation != self.mode_generation or adapter_generation != getattr(self,'adapter_generation',0)):
                            continue
                        self.health_states = health
                        self.last_health = time.monotonic()
                if not config.simulation and (revision!=firmware_revision or time.monotonic()>=firmware_check_at):
                    from .firmware_library import load_target, FirmwareError
                    try:
                        _, firmware_info = load_target(config)
                        firmware_file,firmware_sha256,firmware_issue=firmware_info['file'],firmware_info['sha256'],''
                    except (OSError,FirmwareError,ValueError) as exc:
                        firmware_file,firmware_sha256,firmware_issue='','',str(exc)
                    firmware_revision,firmware_check_at=revision,time.monotonic()+1
                if self.station_cancelled():
                    raise InterruptedError('产测已暂停，正在交接连接')
                with self.lock:
                    if (self.configuring or revision != self.config_revision or config != self.config
                            or mode_generation != self.mode_generation or probe_latch is not self.latch
                            or adapter_generation != getattr(self, 'adapter_generation', 0)):
                        continue
                motor_state, detail = 'unavailable', '请连接或选择 CAN 适配器'
                adapter_info = inventory_status(inventory, config.adapter_sn)
                opened_at = adapter_failure = None
                detected, detected_id = '', None
                if config.simulation:
                    motor_state = 'present' if self.demo_present else 'absent'
                    if self.demo_present:
                        detected, detected_id = 'DEMO-UNPROGRAMMED', 1
                    detail = '离线模拟反馈'
                elif config.adapter_sn and (adapter_info is None or adapter_info['state']=='CONNECTING'):
                    config.validate()
                    extra_ids = [n for n in (recent_node, probe_latch.finished_node if probe_latch.wait_removal else None)
                                 if n is not None]
                    fallback_ids = range(next_scan_id, min(next_scan_id+12,128))
                    maintenance = Maintenance(config,self.station_cancelled,diagnostic_poll=True)
                    try:
                        with log_scope(self.diagnostics.current.bind(phase='discovery')):
                            incoming = maintenance.discover(
                                fallback=not probe_latch.wait_removal, recent_ids=extra_ids, fallback_ids=fallback_ids)
                        detected, detected_id = incoming['sn'], incoming['node_id']
                        next_scan_id = 1
                        motor_state, detail = 'present', f'已识别电机 ID {detected_id}'
                    except InterruptedError:
                        raise
                    except (OSError, RuntimeError, ValueError) as exc:
                        detail = str(exc)
                        cause = exc.__cause__ if isinstance(exc, MotorIdentityUnreadable) and exc.__cause__ else exc
                        usb_control = (getattr(cause, 'diagnostic_context', None) or {}).get('operation')=='WinUsb_ControlTransfer'
                        if maintenance.discovery_opened_at is None or getattr(cause, 'winerror', None) is not None or usb_control:
                            motor_state, adapter_failure = 'adapter_error', cause
                            detail = '等待 CANable 的 USB 通信恢复'
                        elif isinstance(exc, MotorAbsent):
                            motor_state = 'absent'
                            if not probe_latch.wait_removal:
                                next_scan_id = fallback_ids.stop if fallback_ids.stop<128 else 1
                        elif isinstance(exc, MultipleMotors):
                            motor_state = 'multiple'
                        elif isinstance(exc, MotorIdentityUnreadable):
                            motor_state, detected_id = 'identity_error', exc.node_id
                        else:
                            motor_state = 'error'
                    opened_at = maintenance.discovery_opened_at
                if self.station_cancelled():
                    raise InterruptedError('产测已暂停，正在交接连接')
                with self.lock:
                    if (self.configuring or revision != self.config_revision or config != self.config
                            or mode_generation != self.mode_generation or probe_latch is not self.latch
                            or adapter_generation != getattr(self, 'adapter_generation', 0)):
                        continue
                    can_info = adapter_info
                    transition = None
                    if adapter_failure is not None or opened_at is not None:
                        handshake = self.adapter_handshake
                        transition = (handshake.observe(time.monotonic(), adapter_failure) if adapter_failure is not None
                                      else handshake.observe(opened_at))
                        can_info = handshake.info(config.adapter_sn)
                    if can_info is not None and not config.simulation:
                        self.health_states = dict(self.health_states, can=can_info)
                if transition:
                    change, timing = transition
                    label = {'ready':'USB 握手已确认','retrying':'USB 通信暂未就绪，正在重试',
                             'failed':'USB 通信持续失败','recovered':'USB 通信已恢复'}[change]
                    self.diagnostics.current.event('devices.can.handshake.'+change, label,
                        level={'failed':'ERROR','retrying':'WARNING'}.get(change,'INFO'),
                        adapter_sn=config.adapter_sn, **timing)
                    if change=='recovered':
                        self.events.put(('logged_line',f"[CAN 适配器] USB 通信已恢复，首次失败后 {timing['retry_elapsed_s']:.2f} 秒，期间失败 {timing['failed_attempts']} 次。"))
                adapter_paths = tuple(item.get('path') for item in (getattr(self,'adapter_devices',None) or ())
                                      if item.get('serial_number') == config.adapter_sn)
                response_key = (revision, mode_generation, adapter_generation, config.adapter_sn, adapter_paths,
                                bool(getattr(self,'adapter_error',None)), id(probe_latch))
                if last_motor_response and last_motor_response[0] != response_key:
                    last_motor_response = None
                observed_at = time.monotonic()
                observed_presence = {'present':True,'absent':False}.get(motor_state)
                failed = not config.simulation and motor_state in ('absent','error','identity_error')
                confirming = motor_loss.confirming(response_key, failed, observed_at,
                        last_success=last_motor_response[1] if last_motor_response else None)
                if motor_state == 'present' and not config.simulation:
                    last_motor_response = (response_key, observed_at, detected_id)
                elif failed:
                    if confirming:
                        motor_state = 'confirming'
                        detail = '正在重新确认电机通信'
                    elif detail != last_message:
                        self.events.put(('logged_line','电机探测：'+detail))
                        last_message = detail
                else:
                    last_motor_response = None
                present = motor_state == 'present'
                if present:
                    recent_node = detected_id
                    last_message = ''
                observation = present if motor_state in ('present','absent') else None
                probe = dict(motor_probe=motor_state, motor_detail=detail, present=present,
                             node_id=detected_id, sn=detected, target_id=config.target_id, **generation)
                if can_info is not None and not config.simulation:
                    probe['can_status'] = can_info
                known_connection = self.diagnostics.current.context.get('connection_id')
                probe.update(connection_id=known_connection, waiting_removal=probe_latch.wait_removal)
                preview_key = (revision, mode_generation, adapter_generation, motor_state, detail, detected_id, detected,
                               can_info, probe_latch.wait_removal)
                if preview_key != last_probe_key:
                    self.events.put(('motor_probe', probe.copy()))
                    last_probe_key = preview_key
                    last_station_error = None
                if self.station_cancelled():
                    raise InterruptedError('产测已暂停，正在交接连接')
                with self.lock:
                    if (self.configuring or revision != self.config_revision or config != self.config
                            or mode_generation != self.mode_generation or probe_latch is not self.latch
                            or adapter_generation != getattr(self, 'adapter_generation', 0)):
                        continue
                    was_waiting = probe_latch.wait_removal
                    if previous_route is not None and previous_route != response_key:
                        probe_latch.reset_observations()
                    previous_route = response_key
                    probe_latch.observe(observed_presence if was_waiting else observation, observed_at,
                                        (config.adapter_sn, detected_id, detected))
                    changed_workpiece = was_waiting and not probe_latch.wait_removal
                    if changed_workpiece:
                        previous_sn = probe_latch.finished_sn
                        absence_s = None if present else round(observed_at-probe_latch.absent_since,3)
                if changed_workpiece:
                    reason = 'verified_replacement' if present else 'disconnect_confirmed'
                    self.diagnostics.current.event('workpiece.changed',
                        '连续两次读到不同于上一件的电机身份' if present else '已持续确认电机离线',
                        reason=reason, previous_sn=previous_sn, new_sn=detected or None, absence_s=absence_s)
                    self.diagnostics.finish_connection(reason)
                    self.last_health = 0.0
                    self.events.put(('removed', generation))
                    recent_node = None
                connection = self.diagnostics.observe(observation,identity=dict(sn=detected,node_id=detected_id),config=config)
                probe.update(connection_id=connection.context.get('connection_id') if connection else None,
                             waiting_removal=probe_latch.wait_removal)
                if not config.simulation:
                    with log_scope(self.diagnostics.current.bind(phase='printer_health')):
                        printer_info = self.device_health.printer.poll(config,(mode_generation,))
                    with self.lock:
                        if (self.configuring or revision != self.config_revision or mode_generation != self.mode_generation
                                or adapter_generation != getattr(self, 'adapter_generation', 0)):
                            continue
                        if self.health_states.get('printer') != printer_info:
                            self.health_states = dict(self.health_states,printer=printer_info)
                            self.events.put(('device_health',dict(name='printer',info=printer_info,**generation)))
                with self.lock:
                    health_snapshot = dict(self.health_states)
                states = {name:info['state'] for name,info in health_snapshot.items()}
                self.diagnostics.record_health(health_snapshot)
                needed = [] if config.simulation else [key for key in ('can','dyno','power','printer') if states.get(key)!='READY']
                if not config.simulation:
                    network = getattr(self,'production_network',None)
                    network_state = network.state() if network else 'CHECKING'
                    if network_state != 'READY':
                        needed.append('network' if network_state=='OFFLINE' else 'network_check')
                support_ready = not needed
                sn_configured=self.sn_configuration_ready(config)
                if firmware_issue and not config.simulation: needed.append('firmware')
                if not present: needed.append('motor')
                if not sn_configured: needed.append('sn_key')
                if not config.mes_url and not config.simulation: needed.append('mes_url')
                if not config.test_profile_available: needed.append('profile')
                if config.target_id is None: needed.append('target_id')
                if self.latch.wait_removal: needed.append('remove')
                elif present and (self.latch.stable < 2 or changed_workpiece): needed.append('stabilizing')
                profile = compare_incoming_sn(detected,config) if present else {}
                identity = (probe['connection_id'], detected) if (
                    not config.simulation and profile.get('kind')=='existing' and not probe_latch.wait_removal) else None
                if identity != completed_identity:
                    completed_here = bool(identity and completed_on_station(self.storage_root or state_root(), detected))
                    completed_identity = identity
                if completed_here:
                    needed.append('completed_sn')
                ready = not needed
                if present:
                    self.diagnostics.snapshot('connection.product_profile',profile)
                candidate = dict(probe,ready=ready,support_ready=support_ready,
                    profile_ready=config.test_profile_available,sn_configured=sn_configured,blockers=needed,product=profile,device_states=states)
                candidate.update(firmware_file=firmware_file,firmware_sha256=firmware_sha256,firmware_issue=firmware_issue)
                last_station_error = None
                if candidate != last_candidate:
                    self.diagnostics.snapshot('devices.readiness',candidate)
                    self.events.put(('candidate',candidate))
                    last_candidate = candidate
                with self.lock:
                    resume = self.resume_requested
                    # A click during a slow peripheral check needs a new motor identity sample.
                    if not (resume or self.start_requested and start_before_probe):
                        continue
                    self.start_requested = self.resume_requested = False
                    last_candidate = None
                    if not resume and (not ready or self.requested_identity != self.candidate_identity(candidate)):
                        self.diagnostics.current.event('operator.start_cancelled','开测前连接或就绪条件已改变',
                            requested_identity=self.requested_identity,blockers=needed,current=self.candidate_identity(candidate))
                        continue
                    latest = replace(self.config)
                    if (self.closing or self.shutdown.is_set() or self.configuring or self.production_pause.is_set()
                            or self.page != 'production' or self.config_revision != revision or latest != config
                            or adapter_generation != getattr(self, 'adapter_generation', 0)):
                        self.latch.stable = 0
                        continue
                online = None
                if not config.simulation:
                    from .network_status import NetworkLost
                    try:
                        online = self.production_network.begin(resume=resume)
                    except NetworkLost as exc:
                        self.events.put(('logged_line',str(exc)))
                        continue
                with self.lock:
                    if (self.station_cancelled() or self.configuring or revision != self.config_revision
                            or mode_generation != self.mode_generation or adapter_generation != getattr(self, 'adapter_generation', 0)):
                        continue
                    self.busy = True
                    motor_loss = ConnectionCheck(MOTOR_FEEDBACK_TIMEOUT_S)
                    last_motor_response = None
                hardware_ports = {name:port for name in ('power','dyno')
                    if isinstance(port:=getattr(self.device_health,name+'_port',None),str) and port}
                with log_scope(self.diagnostics.current.bind(phase='hardware_handoff')):
                    self.device_health.release('production_started')
                    log_event('hardware.handoff.confirmed',from_owner='idle_monitor',to_owner='production',
                              ports=hardware_ports,motor_id=detected_id,config_revision=revision)
                self.scan_in_progress = False
                self.events.put(('busy',True))
                def emit(kind,value):
                    self.events.put((kind,value))
                    if config.simulation and kind=='step' and value['status']=='RUNNING':
                        WindowConsole.cancelled.wait(.55)  # 预览可看到真实状态机的各步骤。
                if not config.simulation:
                    # Files are maintained directly: capture the latest APP at actual start.
                    from .firmware_library import load_target
                    _, start_app = load_target(config)
                    firmware_sha256 = start_app['sha256']
                    self.diagnostics.current.event('firmware.start_snapshot', **start_app)
                runner = StationRunner(config,root=self.storage_root,emit=emit,cancelled=self.station_cancelled,
                                       delivery=self.delivery,log_target=self.diagnostics.current,online=online,
                                       firmware_sha256=firmware_sha256, hardware_ports=hardware_ports)
                if not resume and runner.already_completed(detected):
                    self.events.put(('completed_motor',detected))
                    self.latch.completed(config.adapter_sn, detected, detected_id)
                    continue
                if not resume and runner.pending():
                    # 断电遗留流程不盲目续写、续打；记录保留供工程人员处理。
                    runner.close_pending('新工件开始前自动隔离上次未完成记录；未重发取号或打印请求')
                writer = EventWriter(self.events,self.diagnostics.current)
                errors = EventWriter(self.events,self.diagnostics.current,'ERROR')
                try:
                    with log_scope(self.diagnostics.current),redirect_stdout(writer),redirect_stderr(errors):
                        record = runner.resume() if resume else runner.begin(detected,detected_id)
                finally:
                    writer.finish()
                    errors.finish()
                steps = record.get('steps', {})
                verified_sn = None
                if not unconfirmed_cleanup_notes(record.get('error_notes', ())):
                    if steps.get('write_sn')=='DONE':
                        verified_sn = record.get('module_sn')
                    elif 'write_sn' not in steps and steps.get('base_sn')=='DONE':
                        verified_sn = record.get('base_sn')
                self.latch.completed(config.adapter_sn, verified_sn, config.target_id)
                if self.production_pause.is_set():
                    unsafe_notes = unconfirmed_cleanup_notes(record.get('error_notes', ()))
                    if unsafe_notes:
                        self.handoff_error='；'.join(unsafe_notes)
                if record['status'] not in ('COMPLETE','DISCARDED'):
                    runner.close_pending('工位异常自动归档，保留原 SN、requestId、打印状态和错误日志；禁止盲重试')
                self.started_sessions += 1
            except BaseException as exc:
                last_candidate = None
                last_motor_response = None
                changed = self.busy or str(exc) != last_message
                if changed:
                    expected = self.station_cancelled() and isinstance(exc,InterruptedError)
                    self.diagnostics.current.event('controller.paused' if expected else 'controller.exception',
                                                   '产测暂停并交接连接' if expected else '工位控制线程异常',
                                                   level='INFO' if expected else 'ERROR', error=None if expected else exc,
                                                   busy=self.busy, config=config)
                if self.production_pause.is_set():
                    unsafe_notes = unconfirmed_cleanup_notes(getattr(exc,'__notes__', ()))
                    if unsafe_notes:
                        self.handoff_error='；'.join(unsafe_notes)
                with self.lock:
                    current_scan = (not self.station_cancelled() and not self.configuring
                                    and revision == self.config_revision and mode_generation == self.mode_generation
                                    and adapter_generation == getattr(self, 'adapter_generation', 0))
                    if current_scan and not self.busy:
                        self.start_requested = False
                        self.latch.observe(None,time.monotonic())
                if current_scan:
                    self.diagnostics.observe(None,config=config)
                    if not self.busy:
                        fault = revision, mode_generation, adapter_generation, str(exc), self.latch.wait_removal
                        if fault != last_station_error:
                            last_station_error = fault
                            self.events.put(('motor_probe',dict(motor_probe='station_error',motor_detail=str(exc),
                                present=False,node_id=None,sn='',target_id=config.target_id,
                                connection_id=None,waiting_removal=self.latch.wait_removal,
                                **generation)))
                if changed:
                    self.events.put(('logged_line',str(exc)))
                if self.busy:
                    self.latch.completed()
                    self.events.put(('failed',dict(message=self.diagnostics.redact(str(exc)),
                        notes=self.diagnostics.redact(getattr(exc,'__notes__',[])),
                        diagnostic=self.diagnostics.redact(error_details(exc)),
                        log_path=str(self.diagnostics.current.path))))
                elif changed:
                    last_message = str(exc)
            finally:
                self.scan_in_progress = False
                if self.busy:
                    with self.lock:
                        self.busy = False
                        self.adapter_handshake = AdapterHandshake()
                    self.events.put(('busy',False))

    def reset_workpiece_progress(self):
        for index,(name,label) in enumerate(STEPS,1):
            self.steps.item(name,values=(f'{index:02d}   {label}','等待'),tags=())
        self.refresh_progress()

    def refresh_progress(self):
        completed=sum(self.steps.item(name,'values')[1] in ('完成','沿用旧流程') for name,_ in STEPS)
        self.progress['value']=completed
        self.progress_text.set(f'{completed} / {len(STEPS)}')

    @staticmethod
    def candidate_identity(value):
        return (value['config_revision'], value['mode_generation'], value.get('connection_id'),
                value.get('node_id'), value.get('sn'))

    def set_prompt(self, title, hint, color='#24364D'):
        self.banner.set(title)
        self.hint.set(hint)
        self.banner_label.configure(foreground=color)

    def show_idle_prompt(self, candidate=None):
        if self.terminal_prompt:
            title,hint,color = self.terminal_prompt
            if candidate and candidate.get('waiting_removal') and title!='请先断开工装电源':
                can = candidate.get('device_states',{}).get('can')
                if can in ('CHECKING','CONNECTING','ERROR','OFFLINE') or candidate.get('motor_probe')=='adapter_error':
                    if color=='#138365':
                        title,hint,color = '等待 CANable 恢复连接', title+'。USB 恢复后自动识别下一台。', '#B27813'
                    else:
                        hint = '等待 CANable 恢复连接。'+hint
            self.set_prompt(title,hint,color)
        elif self.drivers_blocking():
            self.set_prompt('正在准备设备驱动，请稍候','如 Windows 提示管理员授权，请联系现场负责人允许安装。')
        elif self.config_error:
            self.set_prompt('请联系工程人员检查工位配置',self.config_error,'#C13F50')
        elif not self.config.automatic:
            self.set_prompt('设备监视已暂停','请联系工程人员在工位配置 → 维护与诊断中启用设备监视。')
        elif candidate is None:
            self.set_prompt('正在检查工位，请稍候','正在识别设备并核对开测条件。')
        else:
            title,hint=self.candidate_prompt(candidate, next_motor=self.next_motor)
            self.set_prompt(title,hint,'#138365' if candidate.get('ready') else '#24364D')

    @staticmethod
    def candidate_prompt(value, *, next_motor=False):
        blockers=value.get('blockers',())
        probe=value.get('motor_probe')
        can = value.get('can_status',{})
        if can.get('state')=='CONNECTING':
            return '正在连接 CANable，请稍候', can['detail']
        if probe=='station_error':
            return '工位检查异常，请联系工程人员','开测已暂停，具体错误见下方日志。'
        if value.get('device_states',{}).get('can') == 'CHECKING':
            return '正在确认 CAN 适配器，请稍候','正在重新枚举 USB 设备。'
        if probe=='adapter_error' or can.get('state')=='ERROR':
            return 'CANable 暂不可用，正在重连','请检查适配器的 USB 连接。恢复后工位会自动识别电机。'
        if probe=='unavailable' or 'can' in blockers:
            return '请检查 CAN 适配器','确认 USB 已接好。接有多只适配器时，请在工位设备中选择本工位的 CANable。'
        if probe=='multiple':
            return '请只连接一台待测电机','当前有多个节点应答，请核对工装接线。'
        if probe=='confirming':
            return '正在确认电机通信，请稍候','暂未收到本轮应答，正在重新识别。确认完成后可开始测试。'
        if probe=='identity_error':
            return '请检查电机连接，身份读取未完成','已收到节点应答，请检查电源和 CAN 线，等待读取电机身份。'
        if probe=='error':
            return '请检查电机通信','核对工装电源和 CAN 接线，通信恢复后会自动重新识别。'
        if not value['present']:
            if value.get('connection_id') and not next_motor:
                return '电机反馈中断，请检查接线','如已取下电机，请等待工位确认断开。'
            return ('请接入下一台电机' if next_motor else '请接入待测电机'), '固定好电机，接好电源和 CAN 线，等候自动识别。'
        if 'completed_sn' in blockers:
            return '本机已有完成记录，请更换电机','已完成的正式 SN：'+value['sn']
        missing = [READINESS_LABELS.get(k,k) for k in blockers if k not in ('remove','stabilizing')]
        if missing:
            if any(k in blockers for k in ('firmware','profile','target_id','sn_key','mes_url')):
                title='请联系工程人员完善工位配置'
            elif 'network_check' in blockers:
                title='正在确认 MES 网络，请稍候'
            elif 'network' in blockers:
                title='请连接网络并确认 MES 可达'
            elif 'dyno' in blockers and value.get('device_states',{}).get('dyno') == 'CHECKING':
                title='正在确认测功机连接，请稍候'
            elif 'dyno' in blockers:
                title='请检查测功机连接'
            elif 'power' in blockers and value.get('device_states',{}).get('power') == 'CHECKING':
                title='正在确认加载电源连接，请稍候'
            elif 'power' in blockers:
                title='请检查工装电源连接'
            elif 'printer' in blockers:
                printer_state = value.get('device_states',{}).get('printer')
                if printer_state == 'CHECKING':
                    title='正在查询标签打印机，请稍候'
                elif printer_state == 'UNKNOWN':
                    title='正在重新确认标签打印机状态'
                else:
                    title='请检查标签打印机'
            else:
                title='请等待工位就绪'
            hint='待就绪：'+'、'.join(missing)+'。'
            if value.get('firmware_issue'):
                hint+='请在工位配置中核对 APP 文件，详情见日志。'
        elif value.get('ready'):
            title,hint='电机已就绪，请点击开始测试','点击一次即可，工位将自动完成本件测试。'
        else:
            title,hint='已检测到电机，请稍候','正在确认来料身份和工位设备。'
        product = value.get('product',{})
        if value.get('ready') and product.get('expected'):
            expected=product['expected']
            hint=f"本件配置：{expected['project']} / {expected['category']} / {expected['subcategory']}，目标 ID {JOINT_NODE_IDS.get(expected['category'],'—')}。"
        if product.get('differences'):
            keys = product['differences']
            old = ' / '.join(product['observed'][key] for key in keys)
            new = ' / '.join(product['expected'][key] for key in keys)
            advisory = f'请核对来料 SN 中的 {old} 与工位配置 {new}。'
            hint = hint+advisory if missing else advisory
        return title,hint

    def poll(self):
        start = time.monotonic()
        lag = max(0,start-self.poll_due)
        timing = self.ui_timing
        timing['ticks'] += 1
        timing['max_lag_ms'] = max(timing['max_lag_ms'],round(lag*1000,1))
        timing['max_queue'] = max(timing['max_queue'],self.events.qsize())
        try:
            if lag>=5 and not self.busy and not self.closing and self.page=='production' and self.dependencies_ready:
                self.restart_idle_probes()
                self.show_adapter_status()
                self.diagnostics.current.event('devices.monitor.resumed','监视长时间未刷新，正在重新确认工位设备',
                                               gap_s=round(lag,2))
            self.process_events()
        except Exception as exc:
            self.callback_exception(type(exc),exc,exc.__traceback__)
        finally:
            elapsed = time.monotonic()-start
            timing['max_work_ms'] = max(timing['max_work_ms'],round(elapsed*1000,1))
            if max(lag,elapsed)>=.25:
                timing['stalls'] += 1
            if start-self.ui_interval_started>=300 or timing['stalls'] and start-self.ui_interval_started>=5:
                self.diagnostics.current.event('ui.performance',page=self.page,busy=self.busy,
                    interval_s=round(start-self.ui_interval_started,2),**timing)
                self.ui_interval_started=start
                self.ui_timing=dict.fromkeys(timing,0)
            if not self.shutdown.is_set():
                delay = 10 if not self.events.empty() else 16 if self.page=='control' else 50
                self.poll_due=time.monotonic()+delay/1000
                self.root.after(delay,self.poll)

    def process_events(self):
        if self.closing:
            return
        statuses=dict(RUNNING='进行中',DONE='完成',FAILED='失败',DISCARDED='已报废',PENDING='待配置',UNKNOWN='异常已记录',
                      LEGACY='沿用旧流程',COLLECTED='已采集，待判定',INCOMPLETE='未完成',WAITING='等待')
        started=time.monotonic()
        handled=0
        while (not self.events.empty() and handled<GUI_EVENT_LIMIT
               and time.monotonic()-started<GUI_EVENT_BUDGET_S):
            kind,value=self.events.get_nowait()
            handled+=1
            if kind=='software_update':
                self.software_update_event(*value)
                if self.closing:
                    return
                continue
            if kind.startswith('control_'):
                self.control_page.event(kind,value)
                continue
            if kind in ('device_health','motor_probe','candidate','removed','serial_inventory') and not self.production_event_current(value):
                continue
            if kind=='driver_setup':
                self.driver_event(value)
            elif kind=='mes_reachability':
                self.write_log('[产测网络] '+('MES 网络可达' if value else 'MES 网络持续不可达，请检查工位网络或服务地址。'))
                if not value and not self.busy and not self.config.simulation:
                    self.ready_to_start=self.start_requested=self.resume_requested=False
                    self.stop.config(state='disabled')
            elif kind=='network_status':
                from .network_status import network_messages
                self.network_snapshot=value
                for level,message in network_messages(value):
                    self.write_log('[网络] '+message,level=level,persist=False)
            elif kind=='dependency':
                label={'serial':'串口通信','reportlab':'报告生成','fitz':'报告图片渲染','oss2':'OSS 上传','requests':'HTTP 客户端'}.get(value['module'],value['module'])
                self.write_log('[环境] '+label+'：'+('加载成功' if value['ok'] else '加载失败：'+value['error']),
                    level='INFO' if value['ok'] else 'ERROR',persist=False)
            elif kind=='serial_inventory':
                ports=value['ports']
                description='；'.join(item['device']+' · '+(item.get('description') or '未提供描述') for item in ports) or '未检测到串口'
                if value.get('error'): description='串口枚举失败：'+value['error']
                signature=(tuple((item['device'],item.get('description')) for item in ports),value.get('error'))
                self.status_log('serial.inventory',signature,'[串口枚举] '+description,
                    level='WARNING' if value.get('error') else 'INFO')
            elif kind=='ready':
                self.dependency_failures=list(value)
                self.refresh_environment()
                self.write_log('[环境] '+('依赖加载失败，设备探测未启动。' if value else '全部运行依赖已就绪，启动后台服务和 CANable 枚举；设备监视按工位配置执行。'),level='ERROR' if value else 'INFO')
                if value:
                    self.banner.set('运行环境未就绪')
                    self.hint.set('请联系工程人员处理，详细原因已记录。')
                    self.write_log('缺少依赖：'+', '.join(value))
                else:
                    self.dependencies_ready=True
                    self.configure_driver_manager()
                    self.configure_printer_service()
                    self.configure_delivery()
                    self.show_idle_prompt()
                    self.worker=threading.Thread(target=self.controller,name='factory-station',daemon=False)
                    self.worker.start()
                    if self.adapter_monitor is None:
                        self.adapter_monitor = AdapterMonitor(lambda value:self.events.put(('adapters',value)), self.shutdown)
                        self.adapter_monitor.start()
            elif kind=='firmware_library':
                self.firmware_panel.complete(value)
                self.status_log('firmware.library',(self.firmware_panel.target.get(),self.firmware_panel.note.get()),
                    '[固件] '+self.firmware_panel.target.get()+'；'+self.firmware_panel.note.get())
            elif kind=='adapters':
                self.update_adapters(value)
            elif kind=='device_health':
                name, info = value['name'], value['info']
                if name in ('dyno','power') and info['state'] != 'CHECKING':
                    key = name + '_port'
                    result = (tuple(info.get('matched_ports', ())), info.get('active_port'))
                    if self.serial_results.get(key) != result:
                        self.serial_results[key] = result
                        self.refresh_serial_field(key)
                if name=='printer' and 'printer_names' in info:
                    self.field_widgets['printer_name'].configure(values=info['printer_names'])
                if name != 'can' or self.adapter_monitor is None:
                    self.device_state(name, info['state'], info['detail'])
            elif kind=='health':
                for name,info in value.items(): self.device_state(name,info['state'],info['detail'])
            elif kind=='report_delivery':
                if value.get('delivery_revision',self.delivery_revision) != self.delivery_revision:
                    continue
                pending,blocked,done=(value.get(k,0) for k in ('pending','blocked','succeeded'))
                text=f'报告上传：待传 {pending} · 需处理 {blocked} · 已完成 {done}'
                if value.get('active'): text+=' · 上传中'
                elif value.get('error') and not pending and not blocked:
                    text='报告上传：等待配置' if value.get('configuration_blocked') else '报告上传：队列检查异常'
                reason = value.get('reason') or value.get('error') or ''
                details = [str(x) for x in (value.get('error'),reason) if x]
                if blocked:
                    details.append('请按上述原因核对原报告目录或服务配置。已有正式 SN 的工件无需重新取号。')
                elif pending:
                    details.append('报告已在本地排队，后台会继续处理。')
                self.delivery_details=self.diagnostics.redact('\n'.join(dict.fromkeys(details)))
                self.upload_status.set(text)
                self.status_log('delivery.queue',(pending,blocked,done,bool(value.get('active')),value.get('error'),reason),
                    '[报告队列] '+text+('；'+reason if reason else ''),
                    level='WARNING' if blocked or value.get('error') else 'INFO')
                message=value.get('notice') or value.get('error')
                if message and message != self.last_delivery_message:
                    self.last_delivery_message=message
                    self.write_log(message,persist=False)  # Upload worker has the original motor's log target.
            elif kind=='printer_service':
                if value['service_revision']!=self.printer_service_revision: continue
                self.printer_service_state.set(value['detail'])
                self.status_log('printer.service',(value['state'],value['detail']),'[打印服务] '+value['detail'],
                    level='ERROR' if value['state']=='ERROR' else 'INFO')
                self.last_health=0.0
                if value['state']=='ERROR': self.device_state('printer','ERROR',value['detail'])
                elif value['state']=='STARTING': self.device_state('printer','CHECKING',value['detail'])
            elif kind=='printer_check':
                self.printer_check_button.config(state='normal')
                self.printer_test_button.config(state='normal')
                if value['config_revision']!=self.config_revision: continue
                data=value.get('response',{}).get('data',{})
                if 'allPrinters' in data: self.field_widgets['printer_name'].configure(values=data['allPrinters'])
                if value['ok']:
                    if not self.config_error: self.settings_error.set('')
                    self.settings_notice.set('测试标签已提交队列，请核对实际出纸和扫码。' if value.get('test_print') else
                        '打印服务及指定队列已就绪；本次检查未提交打印任务。')
                else:
                    self.settings_notice.set('')
                    self.settings_error.set(value['message'])
            elif kind=='logs_exported':
                ok,detail = value
                self.export_button.config(state='normal')
                self.settings_notice.set(('诊断包已保存至 ' if ok else '诊断包导出失败：')+detail)
            elif kind in ('motor_probe','candidate'):
                probe=value.get('motor_probe') or ('present' if value['present'] else 'absent')
                if not self.busy and 'can_status' in value:
                    can_info = value['can_status']
                    self.device_state('can', can_info['state'], can_info['detail'])
                if probe!='station_error':
                    motor_states={'present':'SIMULATED' if self.config.simulation else 'READY','absent':'OFFLINE',
                                  'multiple':'ERROR','identity_error':'ERROR','error':'ERROR','adapter_error':'WAITING',
                                  'unavailable':'WAITING','confirming':'CHECKING'}
                    detail=f'来料 ID {value["node_id"]}' if value['present'] else value.get('motor_detail') or '等待电机反馈'
                    self.device_state('motor',motor_states.get(probe,'CHECKING'),detail)
                if kind=='motor_probe':
                    if self.busy or self.terminal_prompt or value.get('waiting_removal'):
                        continue
                    if not value['present'] or self.ready_identity!=self.candidate_identity(value):
                        self.ready_to_start=False
                        self.ready_identity=None
                        self.stop.config(state='disabled')
                        self.show_idle_prompt(value)
                    continue
                blockers=tuple(value.get('blockers',()))
                condition='已就绪，等待点击开始测试。' if value['ready'] else '等待 '+('、'.join(READINESS_LABELS.get(item,item) for item in blockers) or '设备识别完成')
                self.status_log('readiness',(value['ready'],blockers),'[开测条件] '+condition)
                if value.get('present'):
                    self.status_log('motor.identity',(value.get('connection_id'),value.get('node_id'),value.get('sn')),
                        f'[电机识别] 实际 ID {value.get("node_id")}；SN {value.get("sn")}')
                if 'firmware_issue' in value:
                    issue=value['firmware_issue']
                    self.status_log('firmware.target',(value.get('firmware_file'),value.get('firmware_sha256'),issue),
                        '[固件检查] '+(issue or '目标 APP 已校验：'+str(value.get('firmware_file'))),
                        level='WARNING' if issue else 'INFO')
                if self.terminal_prompt and not self.busy and not value['waiting_removal']:
                    # A configuration/page handoff may discard the one-shot removal event.
                    # The controller's current snapshot still carries the removal latch.
                    self.terminal_prompt=None
                    self.reset_workpiece_progress()
                    self.next_motor=True
                self.ready_to_start=bool(value['ready'] and not value['waiting_removal'] and not self.terminal_prompt
                                         and not self.busy and not self.config_error and self.config.automatic)
                self.ready_identity=self.candidate_identity(value) if self.ready_to_start else None
                if not self.busy:
                    self.stop.config(text='开始测试',state='normal' if self.ready_to_start and not self.start_requested else 'disabled')
                    if not value['waiting_removal'] and value['present']:
                        self.current_sn.set(value['sn'])
                        self.sn_phase.set('来料 SN · 已识别')
                        self.connection.set(f'来料 ID {value["node_id"]}  →  产品目标 ID {value["target_id"] or "未定义"}')
                    if not self.start_requested and (self.terminal_prompt or not value['waiting_removal']):
                        self.show_idle_prompt(value)
            elif kind=='removed':
                self.reset_workpiece_progress()
                self.current_sn.set('—')
                self.sn_phase.set('SN · 等待识别')
                self.terminal_prompt=None
                self.next_motor=True
                self.show_idle_prompt(dict(present=False,ready=False))
            elif kind=='busy':
                for widget,mode in self.fields: widget.config(state='disabled' if value else mode)
                for widget in (self.auto_control,self.resume_button,self.resolve_button):
                    widget.config(state='disabled' if value else 'normal')
                self.stop.config(text='停止测试' if value else '开始测试',state='normal' if value and not self.stopping else 'disabled')
                if value:
                    self.terminal_prompt=None
                    self.next_motor=False
                    self.ready_to_start=False
                    if not self.stopping:
                        self.set_prompt('测试开始，请保持连接','工位正在处理本件电机。','#2563EB')
                    self.reset_workpiece_progress()
                    for name in ('dyno','power'):
                        self.device_state(name,'IN_USE','由当前测试流程管理连接')
                else:
                    self.stopping=False
                    self.last_health=0
                    if not self.config.simulation and getattr(self,'adapter_inventory',None) is not None:
                        self.show_adapter_status()
            elif kind=='hardware_state':
                directory = getattr(self,'latest_result',None)
                if (not self.busy or self.closing or self.page!='production' or self.terminal_prompt
                        or directory is None or value.get('session')!=Path(directory).name):
                    continue
                if value.get('name') in self.device_widgets:
                    self.device_state(value['name'],value.get('state','IN_USE'),value['detail'])
                if value.get('motion') and not self.stopping:
                    self.set_prompt('电机可能转动，请勿触碰',value['detail'],'#2563EB')
                elif value.get('stopped') and not self.stopping:
                    self.set_prompt('本项正在收尾，请等待',value['detail'],'#2563EB')
            elif kind=='step':
                name,state=value['name'],value['status']
                step_label = '两项性能测试'
                if self.steps.exists(name):
                    label=dict(STEPS)[name]
                    index=[n for n,_ in STEPS].index(name)+1
                    step_label = f'{index:02d} {label}'
                    tag = {'COLLECTED':'PENDING', 'INCOMPLETE':'FAILED','DISCARDED':'FAILED'}.get(state,state)
                    self.steps.item(name,values=(f'{index:02d}   {label}',statuses[state]),tags=(tag,))
                    if state=='RUNNING' and not self.stopping and not self.terminal_prompt:
                        title='请保持连接，等待自动测试'
                        hint=label+'进行中，请保持电源和 CAN 连接。'
                        if name in ('calibrate','kt','tn'):
                            title='电机可能转动，请勿触碰'
                        elif name=='print':
                            title,hint='请等待标签打印','本件完成后，再核对标签并贴标。'
                        elif name in ('report','upload'):
                            title,hint='请稍候，正在保存本件结果',label+'完成后会提示取件。'
                        self.set_prompt(title,hint,'#2563EB')
                    self.refresh_progress()
                self.write_log(step_label+'：'+statuses[state],persist=False)
            elif kind in ('firmware_progress','maintenance_progress'):
                if not self.stopping and not self.terminal_prompt:
                    self.set_prompt('请保持供电和 CAN 连接',value,'#2563EB')
                self.write_log(value,persist=False)
            elif kind=='allocation_wait':
                self.set_prompt('已合格，等待联网取号',value,'#956100')
                self.write_log(value)
            elif kind=='sn': self.current_sn.set(value)
            elif kind=='sn_phase': self.sn_phase.set(value)
            elif kind=='metrics':
                labels={'PASS':'通过','FAIL':'未通过','PENDING':'待定','INCOMPLETE':'未完成'}
                for section in value.get('sections',[]):
                    status=section['status']
                    details=[f"{m['label']} {m['shown']} {m['unit']}".rstrip() for m in section['metrics']]
                    if section.get('note'): details.append(section['note'])
                    line=f"[测量] {section['title']} · {labels.get(status,status)}"
                    if details: line+='　'+'，'.join(details)
                    level='ERROR' if status in ('FAIL','INCOMPLETE') else 'WARNING' if status=='PENDING' else 'INFO'
                    self.write_log(line,persist=False,level=level)
            elif kind=='resultdir': self.latest_result=Path(value)
            elif kind=='completed_motor':
                self.terminal_prompt=('本机已有完成记录，请更换电机','已完成的正式 SN：'+value,'#24364D')
                self.set_prompt(*self.terminal_prompt)
            elif kind=='complete':
                self.terminal_prompt=('本件通过，请取下电机并核对标签',
                    f'核对标签 SN {value["sn"]} 后贴标。','#138365')
                self.set_prompt(*self.terminal_prompt)
                self.current_sn.set(value['sn'])
                self.sn_phase.set('正式 SN · 已写入核对')
            elif kind=='failed':
                failed_step = value.get('step')
                after_failure = False
                for name,_ in STEPS:
                    if name == failed_step or (failed_step=='measure' and name=='kt'):
                        after_failure = True
                    elif after_failure:
                        label,state = self.steps.item(name,'values')
                        if state == '等待':
                            self.steps.item(name,values=(label,'本次未执行'),tags=())
                self.last_failure=self.diagnostics.redact(dict(value,at=datetime.now().astimezone().isoformat(),motor_sn=self.current_sn.get()))
                self.terminal_prompt=(*self.failure_prompt(value),'#C13F50')
                self.set_prompt(*self.terminal_prompt)
                self.write_log(value['message'],persist=False,level='ERROR')
                diagnostic = value.get('diagnostic')
                if diagnostic:
                    stage=value.get('step_label') or dict(STEPS).get(value.get('step'),'工位流程')
                    self.write_log(f'阶段：{stage}；错误编号：{diagnostic["code"]}',persist=False,level='ERROR')
                    self.write_log('排查方向：'+diagnostic['hint'],persist=False)
                if value.get('log_path'):
                    self.write_log('本次日志：'+value['log_path'],persist=False)
                for note in value.get('notes',[]): self.write_log(note,persist=False,level='ERROR')
            elif kind=='log_failure':
                self.write_log(value,persist=False)
                if not self.terminal_prompt and not self.stopping:
                    self.hint.set('日志保存异常，请联系维护人员检查存储空间和目录权限。')
            elif kind in ('log','logged_line'):
                if value.startswith('@panel '):
                    try: self.write_log(json.loads(value[7:]),persist=kind=='log')
                    except ValueError: self.write_log(value,persist=kind=='log')
                else: self.write_log(value,persist=kind=='log')
        self.advance_page_transition()
        self.advance_settings_save()
        self.advance_driver_install()
        self.select_single_adapter()
        self.control_page.tick()
        self.retiring_deliveries = [item for item in self.retiring_deliveries
            if item.thread is not None and item.thread.is_alive()]
        self.retiring_printer_services = [item for item in self.retiring_printer_services
            if item.thread is not None and item.thread.is_alive()]

    @staticmethod
    def failure_prompt(value):
        diagnostic=value.get('diagnostic') or {}
        if unconfirmed_cleanup_notes(value.get('notes', ())):
            return '请先断开工装电源','停机未确认。确认电机和负载停止后再取下隔离，联系工程人员。'
        code=diagnostic.get('code','')
        step=value.get('step')
        if step=='print' and (value.get('status')=='UNKNOWN' or code in
                              ('PRINT_OUTCOME_UNKNOWN','PRINT_ACK_INVALID','PRINT_SERVICE_OUTCOME_UNKNOWN','PRINT_ACK_CONFLICT')):
            return '打印结果未确认，请隔离本件','勿补打或贴标。请工程人员核对实体标签和打印记录。'
        if code == 'PRODUCTION_NETWORK_LOST':
            return '网络中断，请隔离本件',value.get('message','本次数据报废；恢复网络后重新测试。')
        if code == 'CANCELLED':
            return '本次测试已停止','停止结果和加载关闭回执已保存；确认设备停止后再取件。'
        if code == 'CALIBRATION_TEMPERATURE_OUT_OF_RANGE':
            detail = value.get('message') or '校准指令未发送。'
            return '校准前温度异常，请检查本件', detail + '请核对温度和传感器后再复测。'
        if code == 'TEST_QUALITY_FAILED':
            report = '本地报告已保存' if value.get('local_report_generated') else '报告保存未完成，请查看日志'
            return '测试不合格，请隔离本件','KT、T-N 曲线均已采集；'+report+'；不申请正式 SN、不打印、不上传。'
        if step in ('report','upload') and value.get('label_sn'):
            issue = '本地报告保存失败' if step == 'report' else '报告入队未确认'
            return '电机测试通过，请核查报告',f'{issue}。保留本件及标签 {value["label_sn"]}，请工程人员核对原记录，勿重测或重复取号。'
        if code == 'KT_TORQUE_ERROR_LIMIT':
            detail=value.get('message') or '扭矩误差超过工位设定值'
            return '扭矩误差超限，请隔离本件',detail+'；已提前结束，不申请正式 SN，请勿贴合格标签。'
        if code == 'KT_PRETURN_INCOMPLETE':
            reason = value.get('message') or '预转位移或停稳反馈未确认'
            return 'KT 预转未完成', reason + '。请等待转轴停止，联系工程人员检查工装。'
        if code == 'MOTOR_FEEDBACK_STALE':
            return '请取下并隔离本件电机','电机反馈中断，本件测试已停止。请勿贴合格标签，联系工程人员查看日志。'
        stage=value.get('step_label') or dict(STEPS).get(step,'本件测试')
        return '请取下并隔离本件电机',f'{stage}未完成。请勿贴合格标签，详情见日志。'

    def request_stop(self):
        self.diagnostics.current.event('operator.stop_requested', '请求结束测试', busy=self.busy)
        self.start_requested = False
        WindowConsole.cancelled.set()
        if self.busy:
            self.stopping=True
            self.stop.config(state='disabled')
            self.set_prompt('正在停止，请等待电机停稳','工位正在执行收尾，请等待取件提示。','#B27813')

    def resume(self):
        if self.busy:
            return
        self.auto.set(True)
        if self.apply_config():
            self.resume_requested = True

    def resolve_pending(self):
        if self.busy:
            return
        reason = simpledialog.askstring('异常工件归档',
            '填写处理说明（例如：已取下隔离、已人工核对标签）。\n'
            '原 SN、取号请求、报告和待上传任务全部保留，不会删除或重新生成。', parent=self.root)
        if not reason:
            return
        try:
            runner = StationRunner(replace(self.config), root=self.storage_root)
            record = runner.close_pending(reason)
            self.latest_result = Path(record['directory'])
            self.latch.completed()
            self.terminal_prompt=('请取下已归档的异常工件','将本件放入隔离区，等待工位确认断开。','#B27813')
            self.set_prompt(*self.terminal_prompt)
            self.write_log('异常工件处理：'+reason)
        except Exception as exc:
            self.banner.set(str(exc))

    def open_results(self):
        path = self.latest_result or (self.storage_root or state_root())
        path = Path(path)
        path.mkdir(parents=True, exist_ok=True)
        os.startfile(path)

    def open_error_log(self):
        path = Path(self.storage_root or state_root())/'logs'/('preview' if self.config.simulation else 'production')
        try:
            path.mkdir(parents=True, exist_ok=True)
            os.startfile(path)
        except OSError as exc:
            self.diagnostics.current.event('ui.open_log_directory.failed',level='ERROR',error=exc,path=str(path))
            self.write_log('无法打开错误日志：'+str(exc))

    def show_delivery_details(self):
        text = self.upload_status.get()
        if self.delivery_details:
            text += '\n\n'+self.delivery_details
        messagebox.showinfo('报告上传详情',text,parent=self.root)

    def open_test_report(self):
        path = None
        try:
            path = Path(self.storage_root or state_root())/('demo-data' if self.config.simulation else 'data')
            path.mkdir(parents=True, exist_ok=True)
            os.startfile(path)
        except OSError as exc:
            self.diagnostics.current.event('ui.open_report_directory.failed',level='ERROR',error=exc,path=str(path))
            self.write_log('无法打开测试报告：'+str(exc))

    def update_software(self):
        from .software_update import prepare
        from .version import VERSION
        if self.closing:
            return
        if self.update_window is not None:
            self.update_window.lift()
            return
        with self.lock:
            blocked = (self.busy or self.start_requested or self.resume_requested or self.configuring
                or self.pending_page is not None or self.settings_save_pending or self.driver_installing
                or self.control_page.active or self.page != 'production' or self.handoff_error
                or (self.terminal_prompt and self.terminal_prompt[0]=='请先断开工装电源')
                or self.production_pause.is_set() or self.settings_window.state() != 'withdrawn')
            if not blocked and getattr(sys,'frozen',False):
                self.updating = True
                self.production_pause.set()
                self.ready_to_start = False
                self.mode_generation += 1
        if blocked:
            messagebox.showinfo('软件更新','请结束当前操作，关闭工位配置并返回空闲的自动产测页后再更新。',parent=self.root)
            return
        if not self.updating:
            messagebox.showinfo('软件更新','当前从源码运行。现场一键更新请打开根目录的电机产测软件.exe。',parent=self.root)
            return
        self.stop.config(state='disabled')
        self.update_cancel = threading.Event()
        dialog = self.update_window = tk.Toplevel(self.root)
        dialog.title('软件更新')
        dialog.transient(self.root)
        dialog.resizable(False,False)
        frame = ttk.Frame(dialog,padding=16)
        frame.pack(fill='both',expand=True)
        ttk.Label(frame,text='当前上位机 v'+VERSION).pack(anchor='w')
        self.update_message = tk.StringVar(value='正在检查最新版本…')
        ttk.Label(frame,textvariable=self.update_message,width=52,wraplength=410).pack(anchor='w',pady=12)
        self.update_button = ttk.Button(frame,text='取消',command=self.dismiss_update)
        self.update_button.pack(anchor='e')
        dialog.protocol('WM_DELETE_WINDOW',self.dismiss_update)
        dialog.grab_set()
        self.write_log('[软件更新] 正在检查 PMT 正式版本。')
        def worker():
            def emit(kind,value):
                self.events.put(('software_update',(kind,value)))
            try:
                result = prepare(Path(sys.executable).parent,VERSION,lambda msg:emit('progress',msg),
                                 self.update_cancel.is_set)
            except Exception as exc:
                emit('error',str(exc))
            else:
                emit('ready',result)
        self.update_thread = threading.Thread(target=worker,name='software-update',daemon=True)
        self.update_thread.start()

    def dismiss_update(self):
        if self.updating:
            self.update_cancel.set()
            self.update_message.set('正在取消更新…')
            self.update_button.config(state='disabled')
        elif self.update_window is not None:
            self.update_window.destroy()
            self.update_window = None

    def software_update_event(self, kind, value):
        if not self.updating:
            return
        if kind=='progress':
            if not self.update_cancel.is_set():
                self.update_message.set(value)
            return
        if kind=='ready' and value and not self.update_cancel.is_set():
            self.install_on_close = True
            self.update_message.set(f'v{value} 已校验。正在关闭旧版，安装后自动重新打开…')
            self.update_button.config(state='disabled')
            self.write_log(f'[软件更新] v{value} 已校验，待工位释放后安装。')
            self.close()
            return
        cancelled = self.update_cancel.is_set()
        message = ('已取消更新。' if cancelled else '已是最新版本。' if kind=='ready'
                   else '更新未完成，可稍后重试。\n'+value)
        with self.lock:
            self.updating = False
            self.production_pause.clear()
        self.write_log('[软件更新] '+message,level='WARNING' if kind=='error' and not cancelled else 'INFO')
        self.update_message.set(message)
        self.update_button.config(text='关闭',state='normal')
        if cancelled:
            self.dismiss_update()

    def close(self):
        if self.closing:
            return
        with self.lock:
            self.closing = True
            self.shutdown_started = time.monotonic()
            self.start_requested = self.resume_requested = self.ready_to_start = False
            self.pending_page = None
            self.settings_save_pending = False
            self.production_pause.set()
            self.shutdown.set()
        WindowConsole.cancelled.set()
        if getattr(self,'updating',False) and not self.install_on_close:
            self.update_cancel.set()
        self.diagnostics.current.event('application.shutdown.requested',busy=self.busy,
            debug_active=self.control_page.active,scan_in_progress=self.scan_in_progress,
            station_worker_alive=bool(self.worker and self.worker.is_alive()))
        self.control_page.leave()
        if getattr(self, 'driver_manager', None) is not None:
            self.driver_manager.stop()
        for delivery in [*self.retiring_deliveries,self.delivery]:
            if delivery is not None:
                delivery.stop()
        for service in [*self.retiring_printer_services,self.printer_service]:
            if service is not None: service.stop()
        self.settings_window.withdraw()
        if getattr(self,'help_view',None) is not None:
            self.help_view.hide()
        self.stop.config(state='disabled')
        for index in range(self.page_menu.index('end')+1): self.page_menu.entryconfigure(index,state='disabled')
        self.advance_shutdown()

    def owned_threads(self):
        session = self.control_page.session
        candidates = [self.worker,session.thread if session is not None else None]
        from motor_platform.components.dynamometer.client import Dynamometer
        candidates.extend(item._thread for item in Dynamometer.pending_sessions())
        candidates.append(self.printer_check_thread)
        candidates.append(getattr(self,'export_thread',None))
        candidates.append(getattr(self,'update_thread',None))
        candidates.append(getattr(self,'bootstrap_thread',None))
        candidates.append(getattr(getattr(self,'driver_manager',None),'thread',None))
        candidates.append(getattr(getattr(self,'network_monitor',None),'thread',None))
        candidates.append(getattr(getattr(self,'production_network',None),'thread',None))
        candidates.append(getattr(getattr(self,'firmware_panel',None),'thread',None))
        health = getattr(self,'device_health',None)
        if health is not None:
            candidates.append(health.printer.thread)
        candidates.extend(item.thread for item in [*self.retiring_deliveries,self.delivery] if item is not None)
        candidates.extend(item.thread for item in [*self.retiring_printer_services,self.printer_service] if item is not None)
        return list({id(thread):thread for thread in candidates if thread is not None}.values())

    def advance_shutdown(self):
        pending = [thread.name for thread in self.owned_threads() if thread.is_alive()]
        if self.busy or self.scan_in_progress or self.control_page.active or pending:
            message = ('正在停止电机并释放设备连接…' if self.busy or self.scan_in_progress or self.control_page.active
                       else '正在结束本机打印服务，完成后自动关闭…' if any(name.startswith('printer-service') for name in pending)
                       else '正在等待设备驱动准备结束，完成后自动关闭…' if 'device-driver-setup' in pending
                       else '正在结束本机网络检查，完成后自动关闭…' if 'network-status' in pending
                       else '正在保存诊断包，完成后自动关闭…' if 'diagnostic-export' in pending
                       else '正在等待当前报告请求结束并保存状态，完成后自动关闭…')
            self.banner.set(message)
            self.control_page.message.set(message)
            self.hint.set('请等待自动关闭，尚未上传的报告会在下次启动后继续补传。')
            self.diagnostics.current.sample('application.shutdown.waiting',interval=5,
                workers=pending,busy=self.busy,scanning=self.scan_in_progress,debug_active=self.control_page.active,
                elapsed_s=round(time.monotonic()-self.shutdown_started,3),handoff_error=self.handoff_error)
            self.root.after(100,self.advance_shutdown)
            return
        session = self.control_page.session
        unconfirmed = self.handoff_error or (session.failure or '调试失能或释放未确认'
            if session is not None and not session.cleanup_confirmed else '')
        needs_power_off = bool(unconfirmed)
        try:
            self.control_page.finish_storage()
        except OSError as exc:
            self.diagnostics.current.event('application.shutdown.storage_failed',level='ERROR',error=exc)
            unconfirmed = unconfirmed or '显示数据文件关闭失败，请检查日志和磁盘状态'
        self.diagnostics.current.event('application.shutdown.complete',level='ERROR' if unconfirmed else 'INFO',cleanup_confirmed=not bool(unconfirmed),
            cleanup_note=unconfirmed,workers_released=True)
        if unconfirmed:
            self.install_on_close = False
            messagebox.showwarning('退出前状态未确认',self.diagnostics.redact(
                unconfirmed+('\n请先断开工装电源。' if needs_power_off else '\n显示数据可能未完整保存，请核对文件。')+
                '\n错误和收尾记录已保存在日志目录。'),parent=self.root)
        if getattr(self,'install_on_close',False):
            from .software_update import spawn, workspace
            try:
                spawn(workspace(Path(sys.executable).parent)/'installer.exe','--apply-update')
            except OSError as exc:
                self.diagnostics.current.event('software_update.launch_failed',level='ERROR',error=exc)
                messagebox.showerror('软件更新','未能启动安装程序。可以重新打开旧版再试。\n'+str(exc),parent=self.root)
        self.diagnostics.close()
        self.root.destroy()


def main(*, diagnostics=None):
    root = tk.Tk()
    window = FactoryWindow(root, diagnostics=diagnostics)
    previous_hook = threading.excepthook
    previous_unraisable = sys.unraisablehook
    def thread_exception(args):
        window.diagnostics.station.event('application.thread_exception', '后台线程未处理异常',level='ERROR',
            error=args.exc_value.with_traceback(args.exc_traceback),failed_thread=args.thread.name if args.thread else None,
            current_connection_log=window.diagnostics.current.reference)
        window.events.put(('logged_line','后台线程异常，完整堆栈已保存到日志目录。'))
    def unraisable(args):
        window.diagnostics.current.event('application.unraisable', '资源释放等回调中未抛出的异常',level='ERROR',
            error=args.exc_value.with_traceback(args.exc_traceback) if args.exc_value else None,
            error_message=args.err_msg,object_type=type(args.object).__name__)
    threading.excepthook = thread_exception
    sys.unraisablehook = unraisable
    try:
        root.mainloop()
    except BaseException as exc:
        window.diagnostics.current.event('application.unhandled',level='ERROR',error=exc)
        raise
    finally:
        # Keep the process-level station lock through cleanup even if Tk's
        # mainloop exits unexpectedly instead of following WM_DELETE_WINDOW.
        window.shutdown.set()
        window.production_pause.set()
        WindowConsole.cancelled.set()
        session = window.control_page.session
        if session is not None:
            session.disconnect()
        for delivery in [*window.retiring_deliveries,window.delivery]:
            if delivery is not None: delivery.stop()
        for service in [*window.retiring_printer_services,window.printer_service]:
            if service is not None: service.stop()
        for thread in window.owned_threads():
            if thread is not threading.current_thread() and thread.is_alive(): thread.join()
        window.diagnostics.close()
        threading.excepthook = previous_hook
        sys.unraisablehook = previous_unraisable


if __name__ == '__main__':
    from .desktop_entry import main as desktop_main
    desktop_main()
