import serial
import time

try:
    # Open the serial port (replace with your port, e.g., 'COM3' on Windows)
    ser = serial.Serial('COM9', 9600, timeout=1)
    time.sleep(2) # Wait for the connection to establish

    # Example: Send a command to the gauge to request a reading (command may vary)
    ser.write(b'READ\r\n') # Example command; check the manual for the correct one
    time.sleep(1)

    # Read the response from the gauge
    response = ser.readline().decode('utf-8').strip()
    print(f"Received data: {response}")

    # Process the data to extract the pressure value
    # This part will depend on the format of the gauge's output
    # For example, if the response is " Pressure: 10.5 PSI "
    if "Pressure:" in response:
        pressure_value_str = response.split(":")[1].strip().split(" ")[0]
        pressure_value = float(pressure_value_str)
        print(f"Pressure reading: {pressure_value}")

except serial.SerialException as e:
    print(f"Error: {e}")
except Exception as e:
    print(f"An error occurred: {e}")
finally:
    if 'ser' in locals() and ser.isOpen():
        ser.close()