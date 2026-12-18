# Examples

This folder contains basic examples for getting started with the Crazyflie Python library. They cover the core building blocks: connecting, logging, parameters, and simple autonomous flight.

## What's here

| Folder | Description |
|--------|-------------|
| `logging/` | Read sensor data and log variables from the Crazyflie |
| `parameters/` | Read and write parameters, including persistent parameter storage |
| `console/` | Print the console output of a Crazyflie and of its decks, such as the WiFi Camera Deck |
| `apiservice/` | List the API Service endpoints of a Crazyflie, such as decks, read or write their settings, and use the contracts they serve. `stored_camera_settings.py` stores WiFi Camera Deck settings that the Crazyflie applies each time the deck comes up |
| `wifi_camera/` | Use the WiFi Camera Deck: `wifi_camera_stream.py` sets its settings and shows its video, and `camera_settings_file.py` exports, imports and stores its settings as a YAML file, as the Crazyflie client does |
| `autonomy/` | Basic autonomous flight using different commanders |
| `step-by-step/` | Step-by-step tutorial scripts that accompany the [user guides](https://www.bitcraze.io/documentation/repository/crazyflie-lib-python/master/user-guides/) |

## More examples

For more complete and advanced demos see the **[crazyflie-demos](https://github.com/bitcraze/crazyflie-demos)** repository.
