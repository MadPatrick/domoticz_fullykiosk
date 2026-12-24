# 🏠 Fully Kiosk Browser Plugin for Domoticz
![Status](https://img.shields.io/badge/Status-Stable-brightgreen)
![Domoticz](https://img.shields.io/badge/Domoticz-recent%20stable-blue)
![Python](https://img.shields.io/badge/Python-3.7+-yellow)
![License](https://img.shields.io/badge/License-MIT-lightgrey)

Domoticz plugin written in Python to the Fully Kiosk Browser.  
This is an app which works very good with Dashticz on a Tablet. See https://www.fully-kiosk.com/

The plugin currently supports the following 

- Screen on/Off
- Screensaver On/Off
- Battery level
- Charging status
- Charge control via an external Domoticz switch
- Motion Sensor On/Off
- Brightness level

## 💻 Installation

Requires a recent stable Domoticz that supports the extended plugin settings (named setting fields such as *Use HTTPS* and *Refresh interval*).

### 📦 Install the plugin
1. Go in your Domoticz directory using a command line and open the plugins directory:
 ```cd domoticz/plugins```
2. clone the plugin:
 ```git clone https://github.com/MadPatrick/domoticz_fullykiosk```
2. Install the Python dependency:
 ```pip3 install -r domoticz_fullykiosk/requirements.txt```
3. Restart Domoticz:
 ```sudo systemctl restart domoticz```

### ⚙️ Configure the Plugin
In the Domoticz UI, navigate to the Hardware page. 
In the hardware dropdown list there will be an entry called "Fully Kiosk".
Add the hardware to your Domoticz system and fill in the required fields

Set **Charger switch ID** to the Domoticz device ID of the Z-Wave switch that switches the tablet charger. Leave it empty to disable charge control.
Set **Domoticz host** and **Domoticz port** to the local Domoticz web/API endpoint used to switch that device.
If that address is not in Domoticz' *Trusted Networks*, also fill in **Domoticz username** and **Domoticz password**, and enable *Allow Basic-Auth authentication over plain HTTP* in the Domoticz settings.
The plugin starts charging at a random level between 25% and 30%, stops at a random level between 80% and 90%, and switches the charger on as backup when the tablet is unreachable and the charger has been off for 16 hours.

The **Remote Admin password** is sent to the tablet as a URL parameter (that is how the Fully Kiosk API works). Enable **Use HTTPS** (and "Remote Administration via HTTPS" in Fully Kiosk) so it is not sent in plain text over your network.

**Brightness** uses 0-100% in Domoticz and is converted to the 0-255 scale Fully Kiosk uses. *Off* sets the brightness to 0, *On* restores the last level. On Android, brightness 0 is the dimmest setting, not screen off; use the **Screen** switch to turn the screen off.

**Upgrading from 1.1.x or older:** the plugin keeps using the old settings until you open the hardware in Domoticz and save it once with the new fields. After that, an empty field means empty (for example, an empty *Charger switch ID* turns charge control off).

## 🔄 Update the plugin:
When there an update of the plugin you can easlily do an update by:
```
cd domoticz/plugins/domoticz_fullykiosk
git pull
```
And then either restart Domoticz or update the plugin on the Hardware page.

## 🧪 Tests
The tests use a fake Domoticz module and a fake Fully Kiosk / Domoticz API on localhost, so no tablet is needed:
```
python3 -m unittest discover -s tests -v
```
