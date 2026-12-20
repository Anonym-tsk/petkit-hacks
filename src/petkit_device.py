from dataclasses import dataclass
import threading
from typing import Any, Optional

from homeassistant import HomeAssistant


def _parse_int(value: Any) -> Optional[int]:
    if type(value) is int:
        return value
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            return None
    return None


@dataclass(frozen=True)
class DeviceSnapshot:
    device_id: str
    type: Optional[str]
    firmware: Any
    event_type: int
    clean_type: int
    pet_weight: float
    used_times: int
    error: Optional[str]
    version: int = 0


class PetkitDevice:
    def __init__(self, device_id: str):
        self.__device_id = device_id
        self.__type: Optional[str] = None
        self.__firmware: Any = 0
        self.__event_type = 0
        self.__clean_type = 0
        self.__pet_weight: float = 0
        self.__used_times = 0
        self.__errors: list[str] = []
        self.__version = 0
        # {"litter":{"weight":9555,"usedTimes":1,"percent":0,"sandType":0},"k3Id":0,"device":{"sw":1,"pet_in_time":0,"k3LightSwitch":0},"err":{"DC":0,"mcu":0,"scale":0,"falldown":0,"moto_M":0,"moto_D":0,"hallT":0,"hallB":0,"hallH":0,"hallD":0,"hallS":0,"hallO":0,"hallC":0,"PROX":0,"rtc":0,"atmz":0,"full":0,"scaleD":0,"OLED":0},"sensor":{"weight":9585,"stdby_hall":0,"dump_hall":1,"smooth_hall":1,"open_hall":1,"close_hall":0,"top_hall":0,"box_hall":0,"prox_L":0,"prox_R":42},"boxState":1,"other":"heap:75644,runt:65233,res:6,ow:7134078,cw:7132092,zw:7764741,Ls:66,Hs:66,cur:188_657_0,DC:12390,pet:1,PX:200-42,PXS:2147483647-1,ws:0,wcnt:2,md:510,k3c:0,IOT:3_-2319,dtp:12"}
        self.__state: dict[str, Any] = {}
        # зависит от типа события, например такое
        # {"time_in":1749706114,"time_out":1749706228,"auto_clear":1,"is_shit":1,"interval":2,"pet_weight":4444,"shit_weight":0}
        self.__event_data: dict[str, Any] = {}

    def set_type(self, event_type: str):
        self.__type = event_type
        self.__version += 1

    def set_firmware(self, firmware: str):
        self.__firmware = firmware
        self.__version += 1

    def set_state(self, state: object):
        if not isinstance(state, dict):
            return

        self.__state = state
        # TODO: usedTimes не совпадает с отображаемым на экране
        litter = state.get('litter')
        if isinstance(litter, dict):
            used_times = litter.get('usedTimes')
            if type(used_times) is int and used_times >= 0:
                self.__used_times = used_times

        err_map = state.get('err')
        if isinstance(err_map, dict):
            self.__errors = [k for k, v in err_map.items() if type(v) is int and v != 0]

        self.__version += 1

    def set_event(self, event_type: int, event_data: object):
        # eventType=9 - изменение веса
        # eventType=10 - кот посрал
        # eventType=3 - запущена очистка (reason: 0=auto, 3=manual)
        # eventType=5 - завершена очистка (start_reason: 0=auto, 3=manual)
        # eventType=1 - ошибка (content={"err":"hallB"}, state.err.hallB=1)
        # eventType=2 - снятие ошибки (content={"start_time":...,"err":"hallB"}, state.err.hallB=0)
        if not isinstance(event_data, dict):
            return

        new_clean_type = self.__clean_type
        new_pet_weight = self.__pet_weight
        new_errors = list(self.__errors)

        if event_type == 1:
            err = event_data.get('err')
            if err not in (None, ''):
                err_name = str(err)
                if err_name not in new_errors:
                    new_errors.append(err_name)
        elif event_type == 2:
            err = event_data.get('err')
            if err not in (None, ''):
                err_name = str(err)
                new_errors = [e for e in new_errors if e != err_name]
            else:
                new_errors = []
        elif 'err' in event_data:
            err = event_data.get('err')
            if err not in (None, ''):
                new_errors = [str(err)]
            else:
                new_errors = []

        if event_type == 3:
            reason = _parse_int(event_data.get('reason'))
            if reason is not None:
                new_clean_type = reason
        elif event_type == 5:
            start_reason = _parse_int(event_data.get('start_reason'))
            if start_reason is not None:
                new_clean_type = start_reason
        elif event_type in (9, 10):
            pet_weight = _parse_int(event_data.get('pet_weight'))
            if pet_weight is not None and pet_weight >= 0:
                new_pet_weight = pet_weight / 1000

        self.__event_type = event_type
        self.__event_data = event_data
        self.__errors = new_errors
        self.__clean_type = new_clean_type
        self.__pet_weight = new_pet_weight
        self.__version += 1

    def snapshot(self) -> DeviceSnapshot:
        return DeviceSnapshot(
            device_id=self.__device_id,
            type=self.__type,
            firmware=self.__firmware,
            event_type=self.__event_type,
            clean_type=self.__clean_type,
            pet_weight=self.__pet_weight,
            used_times=self.__used_times,
            error=self.error,
            version=self.__version,
        )

    @property
    def device_id(self):
        return self.__device_id

    @property
    def type(self):
        return self.__type

    @property
    def firmware(self):
        return self.__firmware

    @property
    def event_type(self):
        return self.__event_type

    @property
    def clean_type(self):
        return self.__clean_type

    @property
    def pet_weight(self):
        return self.__pet_weight

    @property
    def used_times(self):
        return self.__used_times

    @property
    def error(self):
        return ', '.join(self.__errors) if self.__errors else None


class PetkitDeviceManager:
    def __init__(self):
        self.__lock = threading.RLock()
        self.__devices: dict[str, PetkitDevice] = {}
        self.__ha = HomeAssistant()

    def __get_device_locked(self, device_id: str) -> tuple[PetkitDevice, bool]:
        created = device_id not in self.__devices
        if created:
            self.__devices[device_id] = PetkitDevice(device_id)
        return self.__devices[device_id], created

    def set_type(self, device_id: str, event_type: str):
        with self.__lock:
            device, created = self.__get_device_locked(device_id)
            device.set_type(event_type)
        if created:
            self.__ha.start()

    def set_firmware(self, device_id: str, firmware: str):
        with self.__lock:
            device, created = self.__get_device_locked(device_id)
            device.set_firmware(firmware)
        if created:
            self.__ha.start()

    def set_state(self, device_id: str, state: object):
        with self.__lock:
            device, created = self.__get_device_locked(device_id)
            device.set_state(state)
            snap = device.snapshot()
        if created:
            self.__ha.start()
        self.__ha.process_device_data(snap)

    def set_event(self, device_id: str, event_type: int, event_data: object, state: object = None):
        with self.__lock:
            device, created = self.__get_device_locked(device_id)
            device.set_event(event_type, event_data)
            if state is not None:
                device.set_state(state)
            snap = device.snapshot()
        if created:
            self.__ha.start()
        self.__ha.process_device_data(snap)

    def destroy(self):
        with self.__lock:
            self.__devices = {}
        self.__ha.stop()
