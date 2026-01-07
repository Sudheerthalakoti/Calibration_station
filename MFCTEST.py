# Import the propar module
import propar

# Connect to the local instrument.
el_flow = propar.instrument('COM6')

# Use the get_nodes function of the master of the instrument to get a list of instruments on the network
nodes = el_flow.master.get_nodes()

# Display the list of nodes
for node in nodes:
  print(node)