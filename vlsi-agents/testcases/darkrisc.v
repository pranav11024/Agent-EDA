// Simplified conceptual view of the DarkRISCV core logic
module darkriscv (
    input wire clk,
    input wire rst,
    input wire [32:1] rom_data,
    output reg [32:1] rom_addr,
    input wire [32:1] ram_data_in,
    output reg [32:1] ram_data_out,
    output reg [32:1] ram_addr,
    output reg ram_wreq
);

    // Internal Registers
    reg [32:1] REG [0:31]; // Register file
    reg [32:1] PC;         // Program Counter
    
    // Instruction Decode Signals
    wire [6:0] opcode = rom_data[6:0];
    wire [4:0] rd     = rom_data[11:7];
    wire [4:0] rs1    = rom_data[19:15];
    wire [4:0] rs2    = rom_data[24:20];
    
    // 3-Stage Pipeline State Machine
    reg [1:0] STAGE;

    always @(posedge clk) begin
        if (rst) begin
            PC <= 0;
            STAGE <= 0;
            ram_wreq <= 0;
        end else begin
            case (STAGE)
                // STAGE 0: Fetch Instruction
                2'b00: begin
                    rom_addr <= PC;
                    STAGE <= 2'b01;
                end
                
                // STAGE 1: Decode & Read Registers
                2'b01: begin
                    STAGE <= 2'b10;
                end
                
                // STAGE 2: Execute & Writeback
                2'b10: begin
                    if (opcode == 7'b0110011) begin // R-type (e.g., ADD)
                        REG[rd] <= REG[rs1] + REG[rs2];
                    end else if (opcode == 7'b0010011) begin // I-type (e.g., ADDI)
                        REG[rd] <= REG[rs1] + {{20{rom_data[31]}}, rom_data[31:20]};
                    end
                    
                    PC <= PC + 4;
                    STAGE <= 2'b00; // Loop back to fetch
                end
            endcase
        end
    end
endmodule

