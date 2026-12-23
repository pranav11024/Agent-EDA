module reg_file_32x8 (
    input  wire       clk,
    input  wire       rst_n,
    input  wire       we,          // Write enable
    input  wire [4:0] waddr,       // Write address (0-31)
    input  wire [7:0] wdata,       // Write data
    input  wire [4:0] raddr_a,     // Read address port A
    output wire [7:0] rdata_a,     // Read data port A
    input  wire [4:0] raddr_b,     // Read address port B
    output wire [7:0] rdata_b      // Read data port B
);

    reg [7:0] registers [0:31];
    integer i;

    // Synchronous write with active-low asynchronous reset
    always @(posedge clk or negedge rst_n) begin
        if (!rst_n) begin
            for (i = 0; i < 32; i = i + 1) begin
                registers[i] <= 8'h00;
            end
        end else if (we) begin
            registers[waddr] <= wdata;
        end
    end

    // Asynchronous read ports
    assign rdata_a = registers[raddr_a];
    assign rdata_b = registers[raddr_b];

endmodule
