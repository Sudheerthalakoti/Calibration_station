#import asyncio
from alicat import FlowController
#async def get():
    #async with FlowController(address="COM5", unit="J") as flow_controller:
        #print(await flow_controller.get())

#asyncio.run(get())
from alicat import FlowController
flow_controller FlowController (port='COM5')
print(flow_controller.get())