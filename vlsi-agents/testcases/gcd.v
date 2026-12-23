module gcd(
    input clk,
    input rst,
    input [15:0] a,
    input [15:0] b,
    input start,
    output reg [15:0] result,
    output reg done
);
    reg [15:0] x, y;
    always @(posedge clk) begin
        if (rst) begin
            x <= 0;
            y <= 0;
            done <= 0;
        end else if (start) begin
            x <= a;
            y <= b;
            done <= 0;
        end else if (x != y) begin
            if (x > y)
                x <= x - y;
            else
                y <= y - x;
        end else begin
            result <= x;
            done <= 1;
        end
    end
endmodule
