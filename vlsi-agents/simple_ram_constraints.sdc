create_clock -name clk -period 10 [get_ports clk]

set_input_delay 1.0 -clock clk [get_ports {we addr* din*}]
set_output_delay 1.0 -clock clk [get_ports {dout*}]

set_clock_uncertainty 0.2 [get_clocks clk]
