module top (
    input clk,
    input we,
    input [7:0] addr,
    input [31:0] din,
    output [31:0] dout
);

simple_ram ram_inst (
    .clk(clk),
    .we(we),
    .addr(addr),
    .din(din),
    .dout(dout)
);

endmodule
