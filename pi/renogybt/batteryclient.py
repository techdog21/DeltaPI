from .baseclient import BaseClient
from .utils import bytes_to_int, format_temperature

# Client for Renogy LFP battery with built-in bluetooth / BT-2 module

FUNCTION = {
    3: "READ",
    6: "WRITE"
}

class BatteryClient(BaseClient):
    def __init__(self, config, on_data_callback=None, on_error_callback=None):
        super().__init__(config)
        self.on_data_callback = on_data_callback
        self.on_error_callback = on_error_callback
        self.data = {}
        self.sections = [
            {'register': 5000, 'words': 17, 'parser': self.parse_cell_volt_info},
            {'register': 5017, 'words': 17, 'parser': self.parse_cell_temp_info},
            {'register': 5042, 'words': 6, 'parser': self.parse_battery_info},
            {'register': 5100, 'words': 9, 'parser': self.parse_status_flags},
            {'register': 5122, 'words': 8, 'parser': self.parse_device_info},
            {'register': 5223, 'words': 1, 'parser': self.parse_device_address},
            # Diagnostic extras, most useful first. They must stay last: the first
            # one that goes unanswered ends the read, keeping everything above it.
            {'register': 5109, 'words': 1, 'parser': self.parse_charge_status, 'optional': True},
            {'register': 5048, 'words': 5, 'parser': self.parse_limits, 'optional': True},
            {'register': 5035, 'words': 7, 'parser': self.parse_aux_temps, 'optional': True}
        ]

    def parse_cell_volt_info(self, bs):
        data = {}
        data['function'] = FUNCTION.get(bytes_to_int(bs, 1, 1))
        data['cell_count'] = bytes_to_int(bs, 3, 2)
        for i in range(0, data['cell_count']):
            data[f'cell_voltage_{i}'] = bytes_to_int(bs, 5 + i*2, 2, scale = 0.1)
        self.data.update(data)

    def parse_cell_temp_info(self, bs):
        data = {}
        data['function'] = FUNCTION.get(bytes_to_int(bs, 1, 1))
        data['sensor_count'] = bytes_to_int(bs, 3, 2)
        for i in range(0, data['sensor_count']):
            celcius = bytes_to_int(bs, 5 + i*2, 2, scale = 0.1, signed = True)
            data[f'temperature_{i}'] = format_temperature(celcius, self.config['data']['temperature_unit'])
        self.data.update(data)

    def parse_battery_info(self, bs):
        data = {}
        data['function'] = FUNCTION.get(bytes_to_int(bs, 1, 1))
        data['current'] = bytes_to_int(bs, 3, 2, True, scale = 0.1)   # Pro batteries report deci-amps; 0.01 under-read current (and power) 10x
        data['voltage'] = bytes_to_int(bs, 5, 2, scale = 0.1)
        data['remaining_charge'] = bytes_to_int(bs, 7, 4, scale = 0.001)
        data['capacity'] = bytes_to_int(bs, 11, 4, scale = 0.001)
        self.data.update(data)

    def parse_status_flags(self, bs):
        # Alarm and status registers 5100-5108, kept raw as 4-digit hex words.
        # Bits per Renogy's BMS Modbus Protocol V1.7. The useful ones:
        #   5106 (index 6): 13 charge under-temp protect, 3 using battery module
        #                   power, 2 discharge MOSFET on, 1 charge MOSFET on
        #   5107 (index 7): 15 charging, 14 discharging, 13 heater on,
        #                   11 fully charged, 4 charge low-temp warning
        self.data['status_words'] = [f"{bytes_to_int(bs, 3 + i*2, 2):04x}" for i in range(9)]

    # The three extras are kept raw, like status_words: the protocol document
    # doesn't name this model, and its current scale is already known to differ.
    def parse_charge_status(self, bs):
        # 5109: bit 7 charge enable, 6 discharge enable, 5 and 4 charge
        # immediately, 3 full charge request
        self.data['charge_status'] = f"{bytes_to_int(bs, 3, 2):04x}"

    def parse_limits(self, bs):
        # 5048-5052: cycle count, charge V limit, discharge V limit,
        # charge A limit, discharge A limit (signed)
        self.data['limits_raw'] = [bytes_to_int(bs, 3 + i*2, 2, signed = i == 4) for i in range(5)]

    def parse_aux_temps(self, bs):
        # 5035-5041: BMS board temp, environment sensor count, environment 1-2,
        # heater sensor count, heater 1-2 (temps are signed 0.1 C)
        self.data['aux_temps_raw'] = [bytes_to_int(bs, 3 + i*2, 2, signed = i not in (1, 4)) for i in range(7)]

    def parse_device_info(self, bs):
        data = {}
        data['function'] = FUNCTION.get(bytes_to_int(bs, 1, 1))
        data['model'] = (bs[3:19]).decode('utf-8').rstrip('\x00')
        self.data.update(data)

    def parse_device_address(self, bs):
        data = {}
        data['device_id'] = bytes_to_int(bs, 3, 2)
        self.data.update(data)
