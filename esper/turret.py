# =============================================================================
# ENME 441 - Lab 10: Brokered communication
#
# Code template
#
# Two rules:
#   - _on_message() runs inside check_msg().  No handler may await, sleep, or
#     do network I/O.  Set an attribute or create a task.
#   - Nothing here may call time.sleep().
# =============================================================================

# Teammates: Jason (Jaegeon) Lee, Jenita Shrestha, Merrick Summers, Daniel Zheng

import asyncio
import json
import time
import ssl
import math

from machine import Pin 
from umqtt.simple import MQTTClient

import config
import wifi
from shifter import Shifter
from stepper import Stepper

import urequests

URL_POSITIONS = 'https://mml.umd.edu/enme441/positions.json'
MY_ID = 'microchips and guac'
             
LASER_PIN = 4			# power pin of laser
LASER_HEIGHT = 6.15		# vertical position of laser in cm

PUBLISH_MS = 2000       # time between publish events

class Turret:
    """Two axes and a laser"""

    def __init__(self, az, alt, laser_pin=LASER_PIN):
        self.az = az
        self.alt = alt
        self.laser = Pin(laser_pin, Pin.OUT)
        self.laser.value(0)

        self.firing = False
        self.message = ''
        self.echo = None                # Part F: t0 from the last command
        self._task = None               # the move or shot in flight
        self.notify = None              # set by Comms; call to push telemetry

    # --- laser ---------------------------------------------------------------

    def laser_on(self):
        self.laser.value(1)
        self.firing = True

    def laser_off(self):
        self.laser.value(0)
        self.firing = False

    async def fire(self, seconds=5):
        """Laser on for exactly `seconds`, then off."""
        try:
            for _ in range(seconds * 20):
                if self.firing:
                    self.laser_off()
                else:
                    self.laser_on()
                await asyncio.sleep(0.05) # (1 / (10 Hz * 2)
        finally:
                self.laser_off()

    # --- motion --------------------------------------------------------------

    async def goto(self, az=None, alt=None):
        """Absolute move.  Both axes must arrive together."""
        if az is None:
            az = self.az.angle
        if alt is None:
            alt = self.alt.angle
        await Stepper.go_together((self.az, az), (self.alt, alt))

    async def jog(self, axis, deg):
        """Relative move, degrees."""
        if axis == "az":
            await Stepper.move_together((self.az, deg))
        elif axis == "alt":
            await Stepper.move_together((self.alt, deg))

    async def step(self, axis, steps):
        """Relative move, raw half-steps."""
        deg = steps * 360 / Stepper.STEPS_PER_REV
        if axis == "az":
            await Stepper.move_together((self.az, deg))
        elif axis == "alt":
            await Stepper.move_together((self.alt, deg))

    def zero(self, axis=None):
        """Current position becomes 0 deg, for one axis or both."""
        if axis is None:
            self.az.zero()
            self.alt.zero()
        elif axis == "az":
            self.az.zero()
        elif axis == "alt":
            self.alt.zero()    
            
    def release(self):
        self.az.release()
        self.alt.release()

    def stop(self):
        """Abort everything.  Laser off first."""
        self.laser_off()
        self.release()

    # --- state ---------------------------------------------------------------

    def telemetry(self):
        """Return a dict describing the current state."""
        return {
            'az_angle': self.az.angle, 
            'alt_angle': self.alt.angle,
            'laser_on': self.firing,
            'move_in_progress': self.az._remaining > 0 or self.alt._remaining > 0,
            'last_message_received': self.message
        }

    # --- autonomous targeting sequence ---------------------------------------

    async def auto(self, turret_id=MY_ID, url=URL_POSITIONS, skip_globes=False):
        """Get positions, aim at each globe in sequence, fire"""
        try:
            response = urequests.get(url)
            data = response.json()
            response.close()
        except Exception as e:
            print('Failed to get positions:', e)
            return

        # Compute cartesian coordinates
        my_turret = data['turrets'][turret_id]

        radius_turret = my_turret['r']
        theta_turret = my_turret['theta'] # our turrets angle from 0

        x_turret = radius_turret * math.cos(theta_turret)
        y_turret = radius_turret * math.sin(theta_turret)
        z_turret = LASER_HEIGHT

        # Point turret toward circle's center
        heading = theta_turret + math.pi

        targets = []    # List of (name, az, alt) for all turrets + globes

        enemy_turrets = data['turrets']
        for enemy_name, enemy_position in enemy_turrets.items():
            if enemy_name == turret_id:
                continue

            radius_enemy_turret = enemy_position['r']
            theta_enemy_turret = enemy_position['theta']
            z_enemy_turret = LASER_HEIGHT # assume they're about as tall as us

            x_enemy_turret = radius_enemy_turret * math.cos(theta_enemy_turret)
            y_enemy_turret = radius_enemy_turret * math.sin(theta_enemy_turret)

            # Relative positions of enemies from our turret
            dx = x_enemy_turret - x_turret 
            dy = y_enemy_turret - y_turret
            dz = z_enemy_turret - z_turret

            # Relative azimuth in degrees
            world_az = math.atan2(dy,dx)
            rel_az = (world_az - heading + math.pi) % (2 * math.pi) - math.pi
            az_deg = math.degrees(rel_az)

            # Altitude in degrees
            horiz_dist = math.sqrt(dx**2 + dy**2)
            alt_deg = math.degrees(math.atan2(dz, horiz_dist))
            targets.append((enemy_name, az_deg, alt_deg))
            
        if not skip_globes:
            globes = data['globes']
            print(globes)
            for i, globe in enumerate(globes):
                radius_globe = globe['r']
                theta_globe = globe['theta']
                z_globe = globe['z']

                x_globe = radius_globe * math.cos(theta_globe)
                y_globe = radius_globe * math.sin(theta_globe)

                # Relative positions of globes from our turret
                dx = x_globe - x_turret 
                dy = y_globe - y_turret
                dz = z_globe - z_turret

                # Relative azimuth in degrees
                world_az = math.atan2(dy,dx)
                rel_az = (world_az - heading + math.pi) % (2 * math.pi) - math.pi
                az_deg = math.degrees(rel_az)

                # Altitude in degrees
                horiz_dist = math.sqrt(dx**2 + dy**2)
                alt_deg = math.degrees(math.atan2(dz, horiz_dist))
                
                targets.append((f"globe {i}", az_deg, alt_deg))
        
            
        targets.sort(reverse=True, key=lambda x: x[1])
        print(targets)
        
        for target in targets:
            print(f"TARGET NAME: {target[0]} | TARGET_AZ: {target[1]} degrees | TARGET_ALT: {target[2]} degrees")

            # Move then fire
            await self.goto(az=target[1], alt=target[2])
            await self.fire(seconds=5)
            await asyncio.sleep(1)


class Comms:
    """HiveMQ <-> Turret."""

    def __init__(self, turret):
        self.turret = turret
        self.client = None
        self.connected = False

        turret.notify = self.publish_telemetry

        self.dispatch = {
            'LASER_ON': lambda d: self.turret.laser_on(),
            'LASER_OFF': lambda d: self.turret.laser_off(),
            'FIRE': lambda d: asyncio.create_task(self.turret.fire(d.get('seconds', 3))),
            'GOTO': lambda d: asyncio.create_task(self.turret.goto(d.get('az'), d.get('alt'))),
            'JOG': lambda d: asyncio.create_task(self.turret.jog(d.get('axis'), d.get('deg'))),
            'STEP': lambda d: asyncio.create_task(self.turret.step(d.get('axis'), d.get('steps'))),
            'ZERO': lambda d: self.turret.zero(d.get('axis')),
            'STOP': lambda d: self.turret.stop(),
            'STATUS': lambda d: self.turret.notify(),
            'AUTO': lambda d: asyncio.create_task(self.turret.auto(skip_globes=d.get('skip_globes', False)))
        }
        
    # --- connection ----------------------------------------------------------

    def connect(self):
        """TLS connect, last will, subscribe, announce."""
        ssl_params = {'server_hostname': config.MQTT_BROKER}
        self.client = MQTTClient(
            client_id=config.TERPMAIL_USERNAME,
            server=config.MQTT_BROKER,
            port=config.MQTT_PORT,
            user=config.MQTT_USER,
            password=config.MQTT_PASS,
            keepalive=5,
            ssl=True,
            ssl_params=ssl_params
        )
        # Set callback and connect
        self.client.set_callback(self._on_message)
        self.client.set_last_will(config.TOPIC_STATUS, b'offline', retain=True)  # execute if connection dropped
        self.client.connect()
        self.client.subscribe(config.TOPIC_COMMANDS)
        self.connected = True
        print(f'Connected to MQTT broker, subscribed to {config.TOPIC_COMMANDS}')

        # Publish online status
        self.client.publish(config.TOPIC_STATUS, b'online', retain=True)
   
    # --- incoming ------------------------------------------------------------

    def _on_message(self, topic, msg):
        """umqtt callback.  Runs inside check_msg(), so keep it short."""
        print(f'Received on {topic}: {msg.decode()}')
        self.turret.message = msg.decode()
        try:
            data = json.loads(msg.decode())
            cmd = data.get('cmd', '')
            if cmd in self.dispatch:
                self.dispatch[cmd](data)
            else:
                self.turret.message = f'Unknown command: {cmd}'
        except Exception as e:
            print('Error parsing message:', e)

    async def _rx_loop(self):
        """Poll the broker forever."""
        while True:
            try:
                if self.client: # is server running 
                    self.client.check_msg() 
            except Exception as e:
                print('RX error:', e)
            await asyncio.sleep_ms(100)

    # --- outgoing ------------------------------------------------------------

    def publish_telemetry(self):
        """Send one telemetry packet on the sensor topic."""
        if not self.connected or not self.client:
            return
        state = self.turret.telemetry()
        payload = json.dumps(state)
        self.client.publish(config.TOPIC_SENSOR, payload.encode('utf-8'))

    async def _tx_loop(self):
        """Publish telemetry every PUBLISH_MS forever."""
        while True:
            self.publish_telemetry()
            await asyncio.sleep(PUBLISH_MS/1000)

    # --- entry point ---------------------------------------------------------

    def start(self):
        """Launch both loops as tasks.  Returns immediately."""
        if not self.connected:
            self.connect()
        asyncio.create_task(self._rx_loop())
        asyncio.create_task(self._tx_loop())


async def main():
    wifi.connect()

    Stepper.reset()
    s = Shifter(data=0, latch=3, clock=1)
    az = Stepper(s)             # bits 0-3
    alt = Stepper(s)            # bits 4-7
    az.zero()
    alt.zero()

    turret = Turret(az, alt)
    comms = Comms(turret)
    comms.start()

    while True:
        await asyncio.sleep(1)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    finally:
        Stepper.stop()
        asyncio.new_event_loop()