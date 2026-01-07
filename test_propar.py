import propar

# Use your actual COM port here
el_flow = propar.instrument('COM8')  # e.g. 'COM4', 'COM5', etc.

nodes = el_flow.master.get_nodes()
print(nodes)
